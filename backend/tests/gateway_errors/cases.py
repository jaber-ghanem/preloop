"""The case table for the upstream error corpus (T2.5).

Cases are data: descriptors and inputs, never expectations. Expectations are
what the real functions answer, recorded into
``tests/fixtures/gateway_errors/``. Marker cases are generated from the
module's own marker tuples, so a marker added to ``upstream_errors.py`` makes
the stored fixture stale until it is re-recorded, and a port that never
learned the marker fails the same diff.
"""

from __future__ import annotations

from typing import Any, Callable

from preloop.services import upstream_errors as ue

Descriptor = dict[str, Any]


def exc(
    name: str,
    text: str = "",
    *,
    mro: list[str] | None = None,
    status_code: int | None = None,
    **extra: Any,
) -> Descriptor:
    """A descriptor with the common shape: a class name, a message, a status."""
    attrs: dict[str, Any] = dict(extra.pop("attrs", {}))
    if status_code is not None:
        attrs["status_code"] = status_code
    if text:
        attrs.setdefault("message", text)
    descriptor: Descriptor = {"mro": mro or [name], "str": text, **extra}
    if attrs:
        descriptor["attrs"] = attrs
    return descriptor


def _marker_cases(prefix: str, markers: tuple[str, ...], statuses: list[Any]) -> list:
    cases = []
    for marker in markers:
        for status in statuses:
            label = f"{prefix}: {marker!r} status={status}"
            cases.append(
                (
                    label,
                    exc("ProviderError", f"upstream said {marker}", status_code=status),
                )
            )
    return cases


def exception_cases() -> list[tuple[str, Descriptor]]:
    """Named exception descriptors."""
    cases: list[tuple[str, Descriptor]] = [
        (
            "hosted credit reserved carries its own retry hint",
            exc(
                "CreditHold",
                "held",
                attrs={
                    "error_class": ue.ERROR_CLASS_HOSTED_CREDIT_RESERVED,
                    "retry_after_seconds": 7,
                },
            ),
        ),
        (
            "hosted credit reserved falls back to the header",
            exc(
                "CreditHold",
                "held",
                attrs={"error_class": ue.ERROR_CLASS_HOSTED_CREDIT_RESERVED},
                retry_after="4",
            ),
        ),
        ("opaque failure", exc("Boom", "something broke")),
        ("opaque failure with a 500", exc("Boom", "something broke", status_code=500)),
        (
            "500 with no status code attribute but status",
            exc("Boom", "x", attrs={"status": 502}),
        ),
        ("status taken from code", exc("ResourceExhausted", "x", attrs={"code": 429})),
        ("status out of range is ignored", exc("Boom", "x", status_code=99)),
        ("status above range is ignored", exc("Boom", "x", status_code=600)),
        ("status that is not a number", exc("Boom", "x", attrs={"status_code": "n/a"})),
        (
            "mid-stream fallback",
            exc(
                "MidStreamFallbackError",
                "dropped",
                mro=["MidStreamFallbackError", "APIError"],
            ),
        ),
        (
            "mid-stream fallback behind a billing refusal",
            exc(
                "MidStreamFallbackError",
                "payment required",
                mro=["MidStreamFallbackError"],
            ),
        ),
        (
            "rate limit by class name",
            exc(
                "RateLimitError", "slow down", mro=["RateLimitError", "APIStatusError"]
            ),
        ),
        (
            "rate limit by Retry-After header",
            exc("RateLimitError", "slow down", status_code=429, retry_after="12"),
        ),
        (
            "rate limit with an HTTP-date Retry-After",
            exc(
                "RateLimitError",
                "slow down",
                status_code=429,
                retry_after="Wed, 21 Oct 2026 07:28:00 GMT",
            ),
        ),
        (
            "rate limit with a negative Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="-5"),
        ),
        (
            "rate limit with a padded Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after=" 3 "),
        ),
        (
            "rate limit with underscored Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="1_0"),
        ),
        (
            "rate limit with signed Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="+5"),
        ),
        (
            "rate limit with padded with unit separators Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="\x1f7\x1f"),
        ),
        (
            "rate limit with padded with em spaces Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="\u20037\u2003"),
        ),
        (
            "rate limit with full-width Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="\uff11\uff12"),
        ),
        (
            "rate limit with Arabic-Indic Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="\u0663\u0664"),
        ),
        (
            "rate limit with a float Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="5.0"),
        ),
        (
            "rate limit with an exponent Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="1e3"),
        ),
        (
            "rate limit with hex Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="0x10"),
        ),
        (
            "rate limit with double underscore Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="1__0"),
        ),
        (
            "rate limit with trailing underscore Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="10_"),
        ),
        (
            "rate limit with zero Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="0"),
        ),
        (
            "rate limit with negative zero Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="-0"),
        ),
        (
            "rate limit with a next-line pad Retry-After",
            exc("RateLimitError", "slow down", status_code=429, retry_after="\x853\x85"),
        ),
        (
            "status string that is underscored",
            exc("Boom", "x", attrs={"status_code": "4_29"}),
        ),
        (
            "status string that is full-width",
            exc("Boom", "x", attrs={"status_code": "\uff14\uff12\uff19"}),
        ),
        (
            "status string that is padded",
            exc("Boom", "x", attrs={"status_code": " 429 "}),
        ),
        (
            "status string that is a float",
            exc("Boom", "x", attrs={"status_code": "429.0"}),
        ),
        (
            "status string that is signed",
            exc("Boom", "x", attrs={"status_code": "+429"}),
        ),
        (
            "status string that is unit-separator padded",
            exc("Boom", "x", attrs={"status_code": "\x1f429"}),
        ),
        (
            "status string that is em-space padded",
            exc("Boom", "x", attrs={"status_code": "\u2003429\u2003"}),
        ),
        (
            "status string that is huge",
            exc("Boom", "x", attrs={"status_code": "99999999999999999999999"}),
        ),
        (
            "too many requests class",
            exc("TooManyRequests", "x", mro=["TooManyRequests"]),
        ),
        (
            "resource exhausted class",
            exc("ResourceExhausted", "x", mro=["ResourceExhausted"]),
        ),
        ("unauthorized", exc("AuthenticationError", "bad key", status_code=401)),
        ("forbidden", exc("PermissionDenied", "no", status_code=403)),
        ("payment required", exc("APIError", "pay", status_code=402)),
        ("bad request", exc("BadRequestError", "invalid", status_code=400)),
        ("not found", exc("NotFoundError", "missing", status_code=404)),
        ("unprocessable", exc("UnprocessableEntityError", "bad", status_code=422)),
        ("request timeout status", exc("APIError", "slow", status_code=408)),
        ("too early status", exc("APIError", "early", status_code=425)),
        ("bad gateway", exc("InternalServerError", "bad gateway", status_code=502)),
        (
            "service unavailable",
            exc("ServiceUnavailableError", "down", status_code=503),
        ),
        ("gateway timeout", exc("Timeout", "gateway timeout", status_code=504)),
        ("cloudflare 520", exc("APIError", "x", status_code=520)),
        ("cloudflare 522", exc("APIError", "x", status_code=522)),
        ("cloudflare 524", exc("APIError", "x", status_code=524)),
        ("anthropic overloaded status", exc("APIStatusError", "x", status_code=529)),
        (
            "502 with Retry-After",
            exc("InternalServerError", "x", status_code=502, retry_after="2"),
        ),
        (
            "terminal attribute",
            exc("Boom", "x", status_code=502, attrs={"terminal": True}),
        ),
        (
            "retryable error class attribute",
            exc(
                "Mapped",
                "x",
                status_code=502,
                attrs={"error_class": ue.ERROR_CLASS_NETWORK},
            ),
        ),
        (
            "non-retryable error class attribute",
            exc(
                "Mapped",
                "x",
                status_code=503,
                attrs={"error_class": ue.ERROR_CLASS_UPSTREAM_AUTH},
            ),
        ),
        (
            "opaque error class attribute",
            exc(
                "Mapped",
                "x",
                status_code=502,
                attrs={"error_class": ue.ERROR_CLASS_UPSTREAM_ERROR},
            ),
        ),
        (
            "error class attribute that is unknown",
            exc("Mapped", "x", status_code=502, attrs={"error_class": "something_new"}),
        ),
        (
            "content filter code attribute",
            exc(
                "BadRequestError",
                "blocked",
                status_code=400,
                attrs={"code": "content_filter"},
            ),
        ),
        (
            "content filter code in the body",
            exc(
                "BadRequestError", 'error: {"code": "content_filter"}', status_code=400
            ),
        ),
        (
            "content filter code in single quotes",
            exc("BadRequestError", "error: {'code': 'content_filter'}"),
        ),
        (
            "content filter on a 500",
            exc(
                "BadRequestError",
                "blocked",
                status_code=500,
                attrs={"code": "content_filter"},
            ),
        ),
        (
            "embedded 402 with no status",
            exc(
                "MidStreamFallbackError",
                'OpenrouterException - {"error": {"code": 402}}',
                mro=["MidStreamFallbackError"],
            ),
        ),
        ("embedded 401 in text", exc("Boom", "upstream returned status: 401")),
        ("embedded 403 with equals", exc("Boom", "status_code=403")),
        ("embedded 404 is not terminal", exc("Boom", "code: 404")),
        ("embedded 402 beside a 400 status", exc("Boom", "code: 402", status_code=400)),
        ("embedded 402 beside a 502 status", exc("Boom", "code: 402", status_code=502)),
        ("embedded 4021 is not 402", exc("Boom", "code: 4021")),
        ("embedded 402 then a superscript", exc("Boom", "code: 402\u00b2")),
        ("embedded 402 then a combining mark", exc("Boom", "code: 402\u0301")),
        ("embedded 402 then an Arabic digit", exc("Boom", "code: 402\u0663")),
        ("embedded 402 then a joiner", exc("Boom", "code: 402\u200d")),
        ("embedded 402 then an undertie", exc("Boom", "code: 402\u203f")),
        ("embedded 402 then a Greek mark", exc("Boom", "code: 402\u0345")),
        ("embedded 402 then a Hebrew point", exc("Boom", "code: 402\u05b0")),
        ("embedded 402 then a circled letter", exc("Boom", "code: 402\u24b6")),
        ("embedded 402 then a Devanagari sign", exc("Boom", "code: 402\u0903")),
        ("embedded 402 then a hyphen", exc("Boom", "code: 402-")),
        ("embedded 402 after a unit separator", exc("Boom", "code:\x1c402")),
        ("embedded 402 after a next line", exc("Boom", "status\x85=\x85402")),
        ("embedded 402 after an em space", exc("Boom", "status_code:\u2003402")),
        ("embedded 403 in quotes", exc("Boom", "\"status\":\x1c\"403\"")),
        (
            "content filter after a unit separator",
            exc("BadRequestError", "'code':\x1c'content_filter'", status_code=400),
        ),
        (
            "content filter after a next line",
            exc("BadRequestError", "\"code\"\x85:\x85\"content_filter\"", status_code=400),
        ),
        (
            "content filter in capitals is not one",
            exc("BadRequestError", "'code': 'CONTENT_FILTER'", status_code=400),
        ),
        (
            "hosted tariff by text on a 500",
            exc("Boom", "no operator tariff for this model", status_code=500),
        ),
        (
            "hosted tariff by class name text",
            exc("Boom", "error hosted_tariff_unconfigured", status_code=503),
        ),
        ("hosted tariff on a 502", exc("Boom", "no operator tariff", status_code=502)),
        (
            "transport: connection error",
            exc("ConnectError", "refused", base="connection_error"),
        ),
        ("transport: timeout error", exc("ReadTimeout", "slow", base="timeout_error")),
        ("transport: url error", exc("URLError", "<urlopen error>", base="url_error")),
        (
            "transport: httpx transport",
            exc("ConnectError", "x", base="httpx_transport"),
        ),
        (
            "transport: connection error with Retry-After",
            exc("ConnectError", "x", base="connection_error", retry_after="9"),
        ),
        (
            "litellm connection error by name",
            exc("APIConnectionError", "x", mro=["APIConnectionError"]),
        ),
        (
            "litellm timeout by name",
            exc("APITimeoutError", "x", mro=["APITimeoutError", "APIConnectionError"]),
        ),
        (
            "test double connection error by name",
            exc("_APIConnectionError", "x", mro=["_APIConnectionError"]),
        ),
    ]
    cases += _marker_cases("quota marker", ue._QUOTA_MARKERS, [429])
    cases += _marker_cases(
        "overload marker", ue._OVERLOAD_MARKERS, [None, 500, 502, 503, 504]
    )
    cases += _marker_cases("network marker", ue._NETWORK_MARKERS, [None, 500, 502])
    cases += _marker_cases(
        "protocol marker", ue._PROTOCOL_MISMATCH_MARKERS, [None, 400, 500, 502]
    )
    cases += _marker_cases(
        "policy refusal marker",
        ue.PROVIDER_POLICY_REFUSAL_MARKERS,
        [None, 400, 403, 422, 500],
    )
    cases += _marker_cases("billing marker", ue._BILLING_MARKERS, [None, 400, 500, 502])
    cases += _marker_cases("retryable marker", ue._RETRYABLE_MARKERS, [None, 400, 500])
    cases += _marker_cases(
        "non-retryable marker", ue._NON_RETRYABLE_MARKERS, [None, 500, 502, 429]
    )
    cases += _marker_cases(
        "budget denial marker", ue.PRELOOP_BUDGET_DENIAL_MARKERS, [429, 403]
    )
    cases += _marker_cases(
        "gateway translation marker", ue._GATEWAY_TRANSLATION_MARKERS, [None, 500]
    )
    return cases


def translation_cases() -> list[tuple[str, Descriptor]]:
    """Descriptors for the gateway-translation rule."""
    cases: list[tuple[str, Descriptor]] = [
        (
            "TypeError outside any provider module",
            exc(
                "TypeError",
                "unhashable type: 'dict'",
                base="type_error",
                mro=["LocalTypeError"],
            ),
        ),
        (
            "bare TypeError",
            exc(
                "TypeError", "unhashable type: 'dict'", base="type_error", mro=["Local"]
            ),
        ),
        (
            "TypeError from a litellm class",
            exc(
                "TypeError",
                "x",
                base="type_error",
                mro=["LitellmTypeError"],
                module="litellm.exceptions",
            ),
        ),
        (
            "TypeError from an openai class",
            exc(
                "TypeError",
                "x",
                base="type_error",
                mro=["OpenaiTypeError"],
                module="openai",
            ),
        ),
        (
            "TypeError from an httpx class",
            exc(
                "TypeError",
                "x",
                base="type_error",
                mro=["HttpxTypeError"],
                module="httpx",
            ),
        ),
        (
            "TypeError from a json class",
            exc(
                "TypeError",
                "x",
                base="type_error",
                mro=["JsonTypeError"],
                module="json.decoder",
            ),
        ),
        (
            "TypeError from a module that only starts like litellm",
            exc(
                "TypeError",
                "x",
                base="type_error",
                mro=["Lookalike"],
                module="litellm_extras",
            ),
        ),
        (
            "ValueError with no frames",
            exc("ValueError", "bad", base="value_error", mro=["LocalValueError"]),
        ),
        (
            "ValueError from json",
            exc(
                "JSONDecodeError",
                "bad",
                base="value_error",
                mro=["JSONDecodeError"],
                module="json.decoder",
                frames=["get_optional_params"],
            ),
        ),
        (
            "plain Exception raised in a mapping frame",
            exc("Boom", "x", frames=["get_optional_params"]),
        ),
    ]
    for frame in sorted(ue._PARAM_MAPPING_FRAMES):
        cases.append(
            (
                f"ValueError raised through {frame}",
                exc("LocalValueError", "bad param", base="value_error", frames=[frame]),
            )
        )
    cases += [
        (
            "ValueError raised through an unrelated frame",
            exc("LocalValueError", "bad", base="value_error", frames=["completion"]),
        ),
        (
            "ValueError deep in a mapping call",
            exc(
                "LocalValueError",
                "bad",
                base="value_error",
                frames=["completion", "get_optional_params", "helper"],
            ),
        ),
        (
            "ValueError with a mapping frame at the top only",
            exc(
                "LocalValueError",
                "bad",
                base="value_error",
                frames=["map_openai_params", "completion"],
            ),
        ),
    ]
    wrapper = {
        "mro": ["APIConnectionError"],
        "module": "litellm.exceptions",
        "str": "litellm.APIConnectionError: x",
    }
    inner_type = exc("LocalTypeError", "unhashable", base="type_error")
    inner_value = exc(
        "LocalValueError", "bad", base="value_error", frames=["get_optional_params"]
    )
    inner_plain = exc("LocalValueError", "bad", base="value_error")
    cases += [
        (
            "litellm wrapper around a TypeError (cause)",
            {**wrapper, "cause": inner_type},
        ),
        (
            "litellm wrapper around a TypeError (context)",
            {**wrapper, "context": inner_type},
        ),
        (
            "litellm wrapper around a mapping ValueError",
            {**wrapper, "cause": inner_value},
        ),
        (
            "litellm wrapper around a ValueError with no mapping frame",
            {**wrapper, "cause": inner_plain},
        ),
        ("litellm wrapper around nothing", dict(wrapper)),
        ("litellm wrapper is itself a TypeError", {**wrapper, "base": "type_error"}),
        (
            "litellm wrapper around a litellm error",
            {
                **wrapper,
                "cause": exc(
                    "BadRequestError",
                    "x",
                    base="value_error",
                    mro=["BadRequestError"],
                    module="litellm.exceptions",
                    frames=["get_optional_params"],
                ),
            },
        ),
        (
            "cause wins over context",
            {**wrapper, "cause": inner_plain, "context": inner_type},
        ),
        (
            "a wrapper wrapped once more is not looked through twice",
            {**wrapper, "cause": {**wrapper, "cause": inner_type}},
        ),
        (
            "non-litellm connection error wrapper",
            {
                "mro": ["APIConnectionError"],
                "module": "someother",
                "str": "x",
                "cause": inner_type,
            },
        ),
    ]
    return cases


def recorded_cases() -> list[tuple[int, str | None]]:
    """Statuses and details for the recorded-row classifier."""
    statuses = [
        200,
        302,
        399,
        400,
        401,
        403,
        404,
        408,
        429,
        499,
        500,
        501,
        502,
        503,
        504,
        529,
    ]
    details: list[str | None] = [None, "", "plain failure"]
    for markers in (
        ue.HOSTED_TARIFF_UNCONFIGURED_MARKERS,
        ue._GATEWAY_TRANSLATION_MARKERS,
        ue.PRELOOP_BUDGET_DENIAL_MARKERS,
        ue.PROVIDER_POLICY_REFUSAL_MARKERS,
        ue._QUOTA_MARKERS,
        ue._DISCONNECT_DETAIL_MARKERS,
        ue._NETWORK_MARKERS,
        ue._OVERLOAD_MARKERS,
    ):
        details.extend(markers)
    details += [
        '{"code": "content_filter"}',
        "{'code': 'content_filter'}",
        "{'code':\x1c'content_filter'}",
        "code:\x1c402",
        "code: 402\u00b2",
        "code: 402\u0301",
        "UPPER Overloaded SERVER",
    ]
    pairs = [(s, d) for s in statuses for d in details]
    return pairs


BUDGET_DETAILS: list[str | None] = [
    None,
    "",
    "ordinary failure",
    *ue.PRELOOP_BUDGET_DENIAL_MARKERS,
    "Model Gateway Budget Exceeded for key",
]

ERROR_CLASSES: list[str | None] = [
    None,
    "",
    "something_new",
    *sorted(
        value
        for name, value in vars(ue).items()
        if name.startswith("ERROR_CLASS_") and isinstance(value, str)
    ),
]

DELAY_CASES: list[dict[str, Any]] = [
    {"attempt": attempt, "retry_after": hint, "base": base, "cap": cap}
    for base in (0.2, 0.0, 1.0)
    for cap in (8.0, 0.0)
    for attempt in (0, 1, 3)
    for hint in (None, 0, 3, 100, -4)
]

ATTEMPT_SETTINGS: list[Any] = [3, 1, 0, -2, 5, "4", 2.9]

Group = tuple[str, str, Callable[[], list[dict[str, Any]]]]
