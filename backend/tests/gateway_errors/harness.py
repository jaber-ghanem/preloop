"""Build synthetic exceptions from a language-neutral descriptor, and run the
upstream error classifier over them.

``upstream_errors`` decides from the *shape* of a live exception: its class
names (``RateLimitError`` anywhere in the MRO), the attributes it carries
(``status_code``, ``code``, ``body``, a ``response.headers``), the text those
render to, and for translation errors the module of each base class and the
frames on its traceback. A descriptor states exactly those facts, so a port in
another language can build the same facts and be held to the same answers.

Descriptor keys (all optional except ``mro``):

``mro``
    Derived class names, most derived first. The first is the exception's
    own ``type(exc).__name__`` and part of the classified text.
``module``
    Module name given to the derived classes (default ``tests``); the
    translation rule and the litellm connection wrapper read it.
``base``
    The builtin or library base: ``exception`` (default), ``type_error``,
    ``value_error``, ``connection_error``, ``timeout_error``, ``url_error``
    or ``httpx_transport``.
``str``
    What ``str(exc)`` renders to.
``attrs``
    Attributes set on the exception: ``status_code``, ``status``, ``code``,
    ``message``, ``type``, ``error_type``, ``body``, ``litellm_debug_info``,
    ``error_class``, ``terminal``, ``retry_after_seconds``.
``retry_after``
    The ``Retry-After`` response header, as text.
``frames``
    Function names the exception is raised through, outermost first, which
    become its traceback.
``cause`` / ``context``
    A nested descriptor, linked as ``__cause__`` or ``__context__``.
"""

from __future__ import annotations

import types
import urllib.error
from typing import Any, Optional

import httpx

from preloop.services import upstream_errors as ue

_BASES: dict[str, type] = {
    "exception": Exception,
    "type_error": TypeError,
    "value_error": ValueError,
    "connection_error": ConnectionError,
    "timeout_error": TimeoutError,
    "url_error": urllib.error.URLError,
    "httpx_transport": httpx.TransportError,
}


def build_exception(descriptor: dict[str, Any]) -> Exception:
    """Return a live exception with the facts the descriptor states."""
    base = _BASES[descriptor.get("base", "exception")]
    module = descriptor.get("module", "tests")
    rendered = descriptor.get("str", "")
    cls: Any = base
    for index, name in enumerate(reversed(descriptor["mro"])):
        namespace: dict[str, Any] = {"__module__": module}
        if index == len(descriptor["mro"]) - 1:
            namespace["__str__"] = lambda self, _text=rendered: _text
        cls = type(name, (cls,), namespace)
    exc = cls.__new__(cls)
    for key, value in descriptor.get("attrs", {}).items():
        setattr(exc, key, value)
    if "retry_after" in descriptor:
        exc.response = types.SimpleNamespace(  # type: ignore[attr-defined]
            headers={"retry-after": descriptor["retry_after"]}
        )
    for link, attribute in (("cause", "__cause__"), ("context", "__context__")):
        if link in descriptor:
            setattr(exc, attribute, build_exception(descriptor[link]))
    return _raise_through(exc, descriptor.get("frames", []))


def _raise_through(exc: Exception, frames: list[str]) -> Exception:
    """Raise ``exc`` through functions named ``frames`` so it has a traceback."""
    if not frames:
        return exc
    namespace: dict[str, Any] = {"exc": exc}
    source = f"def {frames[-1]}():\n    raise exc\n"
    inner = frames[-1]
    for outer in reversed(frames[:-1]):
        source += f"def {outer}():\n    {inner}()\n"
        inner = outer
    exec(source, namespace)  # noqa: S102 - fixed template, names from the case table
    try:
        namespace[frames[0]]()
    except BaseException:  # noqa: BLE001 - the point is the traceback
        pass
    return exc


def _classified(exc: Exception) -> Optional[dict[str, Any]]:
    result = ue.classify_upstream_error(exc)
    if result is None:
        return None
    return {
        "error_class": result.error_class,
        "status_code": result.status_code,
        "retry_after_seconds": result.retry_after_seconds,
        "terminal": result.terminal,
    }


def evaluate_exception(descriptor: dict[str, Any]) -> dict[str, Any]:
    """Every exception-level decision the gateway makes about one failure."""
    exc = build_exception(descriptor)
    return {
        "classify": _classified(exc),
        "retryable": ue.is_retryable_upstream_failure(exc),
        "translation_error": ue.is_gateway_translation_error(exc),
        "passthrough_retryable": {
            "no_headers": ue.is_retryable_passthrough_rejection(exc),
            "should_retry_false": ue.is_retryable_passthrough_rejection(
                exc, {"x-should-retry": "false"}
            ),
            "should_retry_true": ue.is_retryable_passthrough_rejection(
                exc, {"x-should-retry": "true"}
            ),
            "should_retry_false_padded": ue.is_retryable_passthrough_rejection(
                exc, {"x-should-retry": " False "}
            ),
        },
    }


def evaluate_recorded(status_code: int, detail: Optional[str]) -> dict[str, Any]:
    """The decisions made from a recorded status and detail alone."""
    return {
        "error_class": ue.classify_recorded_error(status_code, detail),
        "transient": ue.is_transient_recorded_error(status_code, detail),
    }


def evaluate_budget_detail(detail: Optional[str]) -> bool:
    """Whether ``detail`` is the gateway's own budget denial."""
    return ue.is_preloop_budget_denial_detail(detail)


def evaluate_terminal_class(error_class: Optional[str]) -> bool:
    """Whether a recorded ``error_class`` means "do not try again"."""
    return ue.is_terminal_error_class(error_class)


def evaluate_delay(
    *,
    attempt: int,
    retry_after: Optional[int],
    base: float,
    cap: float,
) -> dict[str, float]:
    """The retry delay's two extremes: jitter drawn as 0 and as ``base``."""
    from preloop.services import openai_gateway as gateway

    saved = gateway.settings, gateway.random
    results: dict[str, float] = {}
    try:
        gateway.settings = types.SimpleNamespace(  # type: ignore[assignment]
            model_gateway_upstream_retry_base_seconds=base,
            model_gateway_upstream_retry_after_cap_seconds=cap,
        )
        for label, pick in (("min", lambda lo, hi: lo), ("max", lambda lo, hi: hi)):
            gateway.random = types.SimpleNamespace(uniform=pick)  # type: ignore[assignment]
            results[label] = gateway._upstream_retry_delay_seconds(attempt, retry_after)
    finally:
        gateway.settings, gateway.random = saved  # type: ignore[assignment]
    return results


def evaluate_attempts(configured: Any) -> int:
    """The attempt budget for one upstream call (never below one)."""
    from preloop.services import openai_gateway as gateway

    saved = gateway.settings
    try:
        gateway.settings = types.SimpleNamespace(  # type: ignore[assignment]
            model_gateway_upstream_retry_max_attempts=configured
        )
        return gateway._upstream_retry_max_attempts()
    finally:
        gateway.settings = saved  # type: ignore[assignment]
