"""Evaluate the gateway's client-facing error and header helpers.

Each ``evaluate_*`` takes a language-neutral input and returns what the real
Python function answered, as plain JSON values, so the Rust gateway can be held
to the same table.
"""

from __future__ import annotations

from typing import Any, Optional

from preloop.api.endpoints.openai_gateway import _sanitize_header_value
from preloop.services import model_gateway_denials as denials
from preloop.services import model_gateway_errors as errors
from preloop.utils.secret_scrubbing import scrub_secrets, scrub_with_rule_counts

#: Constructor fields a descriptor may carry (everything else is rejected so a
#: typo cannot silently record a default).
ERROR_FIELDS = frozenset(
    {
        "provider",
        "status_code",
        "message",
        "error_type",
        "param",
        "code",
        "error_class",
        "retry_after_seconds",
        "terminal",
        "provider_detail",
        "origin",
        "upstream_provider",
        "upstream_status",
        "request_id",
        "cause",
    }
)


def build_error(descriptor: dict[str, Any]) -> errors.ModelGatewayAPIError:
    """Build a ``ModelGatewayAPIError`` from a descriptor."""
    unknown = set(descriptor) - ERROR_FIELDS - {"extra_response_headers"}
    assert not unknown, f"unknown descriptor fields: {sorted(unknown)}"
    kwargs = {k: v for k, v in descriptor.items() if k in ERROR_FIELDS}
    error = errors.ModelGatewayAPIError(**kwargs)
    extra = descriptor.get("extra_response_headers")
    if extra is not None:
        error.extra_response_headers = dict(extra)  # type: ignore[attr-defined]
    return error


def evaluate_error(descriptor: dict[str, Any]) -> dict[str, Any]:
    """Body, headers and origin fields of one error."""
    error = build_error(descriptor)
    return {
        "error_type": error.error_type,
        "origin_fields": error.origin_fields(),
        "payload": error.to_payload(),
        "headers": error.response_headers(),
    }


def _detail(detail: errors.UpstreamErrorDetail) -> dict[str, Any]:
    return {
        "message": detail.message,
        "provider_detail": detail.provider_detail,
        "provider_name": detail.provider_name,
        "error_type": detail.error_type,
        "code": detail.code,
    }


def evaluate_detail(raw_message: str) -> dict[str, Any]:
    """``extract_upstream_error_detail`` of one raw message."""
    return _detail(errors.extract_upstream_error_detail(raw_message))


def evaluate_origin_message(
    provider_name: Optional[str], status_code: int, message: str
) -> dict[str, Any]:
    """The labelled message and its inverse."""
    text = errors.upstream_origin_message(provider_name, status_code, message)
    return {"message": text, "inverse": errors.provider_message_from_label(text)}


def evaluate_label(text: Optional[str]) -> dict[str, Any]:
    """``provider_message_from_label`` of arbitrary text."""
    return {"message": errors.provider_message_from_label(text)}


def evaluate_alert_summary(body: Optional[str], limit: Optional[int]) -> dict[str, Any]:
    """``summarize_upstream_body_for_alert`` of one body."""
    if limit is None:
        return {"summary": errors.summarize_upstream_body_for_alert(body)}
    return {"summary": errors.summarize_upstream_body_for_alert(body, limit=limit)}


def evaluate_denial(case: dict[str, Any]) -> dict[str, Any]:
    """A budget denial built from ``(provider, reason, message, reset)``."""
    error = denials.budget_denial_error(
        case["provider"], case["reason"], case["message"], case["reset_seconds"]
    )
    if case.get("extra_response_headers") is not None:
        error.extra_response_headers = dict(  # type: ignore[attr-defined]
            case["extra_response_headers"]
        )
    return {
        "provider": error.provider,
        "preloop_code": error.preloop_code,
        "budget_reset_seconds": error.budget_reset_seconds,
        "is_budget_denial": denials.is_budget_denial(error),
        "payload": error.to_payload(),
        "headers": error.response_headers(),
    }


def evaluate_reraise(case: dict[str, Any]) -> dict[str, Any]:
    """Whether a plain error is a budget denial and how it is re-rendered."""
    error = build_error(case["error"])
    if case.get("budget_reset_seconds") is not None:
        error.budget_reset_seconds = case["budget_reset_seconds"]  # type: ignore[attr-defined]
    out = denials.reraise_as_budget_denial(error, case["provider"])
    return {
        "is_budget_denial": denials.is_budget_denial(error),
        "rewritten": out is not error,
        "provider": out.provider,
        "status_code": out.status_code,
        "payload": out.to_payload(),
        "headers": out.response_headers(),
    }


def evaluate_sanitize(value: str, max_len: Optional[int]) -> dict[str, Any]:
    """``_sanitize_header_value`` of one string."""
    if max_len is None:
        return {"value": _sanitize_header_value(value)}
    return {"value": _sanitize_header_value(value, max_len)}


def evaluate_scrub(text: Optional[str]) -> dict[str, Any]:
    """``scrub_secrets`` plus the per-rule counts."""
    out: dict[str, Any] = {"text": scrub_secrets(text)}
    out["counts"] = scrub_with_rule_counts(text)[1] if text else {}
    return out


# --- CORS -------------------------------------------------------------------

#: Mirrors ``preloop.api.app`` (checked by ``test_cors_settings_match_the_app``).
CORS_DEFAULT_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]


def _cors_app(origins: list[str]) -> Any:
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def endpoint(request: Any) -> Any:
        return JSONResponse({"ok": True}, headers={"X-Preloop-Runtime-Session-Id": "s"})

    return Starlette(
        routes=[
            Route(
                "/{path:path}",
                endpoint,
                methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
            )
        ],
        middleware=[
            Middleware(
                CORSMiddleware,
                allow_origins=origins,
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
                expose_headers=["X-Preloop-Runtime-Session-Id"],
            )
        ],
    )


def evaluate_cors(case: dict[str, Any]) -> dict[str, Any]:
    """The response the gateway's CORS middleware gives one request."""
    from starlette.testclient import TestClient

    origins = ["*"] if case["mode"] == "all" else CORS_DEFAULT_ORIGINS
    client = TestClient(_cors_app(origins))
    response = client.request(
        case["method"], case["path"], headers=case.get("headers") or {}
    )
    headers = {
        key.lower(): value
        for key, value in response.headers.items()
        if key.lower() not in {"content-length", "date", "server"}
    }
    return {"status": response.status_code, "headers": headers, "body": response.text}
