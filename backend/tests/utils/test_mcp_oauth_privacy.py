"""OAuth query credentials must never reach access logs or error telemetry."""

import logging

import pytest

from preloop.utils.mcp_oauth_privacy import MCPOAuthLogFilter
from preloop.utils.sentry_filters import (
    sentry_before_send,
    sentry_before_send_transaction,
)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/mcp-servers/oauth/callback",
        "/api/v1/mcp-servers/synthetic-id/oauth/authorize",
    ],
)
def test_callback_access_log_redaction_and_telemetry(path):
    url = path + "?code=synthetic-secret-code&state=synthetic-secret-state"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "GET", url, "1.1", 302),
        None,
    )
    assert MCPOAuthLogFilter().filter(record)
    assert "synthetic-secret" not in record.getMessage()
    assert len(record.args) == 5  # Uvicorn's AccessFormatter still works.
    event = {"request": {"url": "https://console.example.com" + url}}
    assert sentry_before_send(event, {}) is None
    assert sentry_before_send_transaction(event, {}) is None


def test_flow_webhook_secret_is_redacted_from_access_log():
    url = "/api/v1/webhooks/flows/synthetic-flow-id/synthetic-webhook-secret"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "POST", url, "1.1", 200),
        None,
    )
    assert MCPOAuthLogFilter().filter(record)
    message = record.getMessage()
    assert "synthetic-webhook-secret" not in message
    assert "/api/v1/webhooks/flows/synthetic-flow-id/[redacted]" in message
    assert len(record.args) == 5


def test_flow_webhook_secret_is_scrubbed_from_telemetry():
    path = "/api/v1/webhooks/flows/f-1/synthetic-webhook-secret"
    event = {
        "request": {"url": "https://console.example.com" + path},
        "transaction": path,
        "tags": {"url": "https://console.example.com" + path},
    }
    sent = sentry_before_send(event, {})
    assert sent is not None  # Genuine webhook failures are still reported.
    assert "synthetic-webhook-secret" not in str(sent)
    assert sent["transaction"] == "/api/v1/webhooks/flows/f-1/[redacted]"
    trace = sentry_before_send_transaction({"transaction": path}, {})
    assert trace is not None
    assert "synthetic-webhook-secret" not in str(trace)


@pytest.mark.parametrize(
    "query",
    [
        "?key=synthetic-gemini-key",
        "?alt=sse&key=synthetic-gemini-key",
        "?key=synthetic-gemini-key&alt=sse",
    ],
)
def test_gemini_query_key_is_redacted_from_access_log(query):
    path = "/gemini/v1beta/models/gemini-2.5-pro:streamGenerateContent"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "POST", path + query, "1.1", 200),
        None,
    )
    assert MCPOAuthLogFilter().filter(record)
    message = record.getMessage()
    assert "synthetic-gemini-key" not in message
    assert "key=[redacted]" in message
    assert ("alt=sse" in message) == ("alt=sse" in query)
    assert len(record.args) == 5


def test_key_query_outside_gemini_routes_is_left_alone():
    path = "/api/v1/search?key=topic"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1", "GET", path, "1.1", 200),
        None,
    )
    assert MCPOAuthLogFilter().filter(record)
    assert "key=topic" in record.getMessage()


def test_gemini_query_key_is_scrubbed_from_telemetry():
    url = (
        "https://gateway.example.com/gemini/v1beta/models/m:generateContent"
        "?key=synthetic-gemini-key"
    )
    event = {
        "request": {"url": url, "query_string": "alt=sse&key=synthetic-gemini-key"},
        "tags": {"url": url},
    }
    sent = sentry_before_send(event, {})
    assert sent is not None
    assert "synthetic-gemini-key" not in str(sent)
    assert sent["request"]["query_string"] == "alt=sse&key=[redacted]"

    pairs = {
        "request": {
            "url": url,
            "query_string": [["alt", "sse"], ["key", "synthetic-gemini-key"]],
        }
    }
    sent = sentry_before_send(pairs, {})
    assert sent is not None
    assert "synthetic-gemini-key" not in str(sent)


def test_filter_is_installed_on_every_request_line_logger():
    from preloop.utils.mcp_oauth_privacy import install_mcp_oauth_privacy

    install_mcp_oauth_privacy()
    for name in ("uvicorn.access", "httpx", "httpx2"):
        filters = logging.getLogger(name).filters
        assert any(isinstance(item, MCPOAuthLogFilter) for item in filters), name


def test_httpx_url_objects_are_scrubbed():
    """httpx logs a ``URL`` object, which a string-only filter never saw."""
    import httpx

    url = httpx.URL(
        "http://testserver/gemini/v1beta/models/m:generateContent"
        "?key=synthetic-gemini-key"
    )
    record = logging.LogRecord(
        "httpx",
        logging.INFO,
        "",
        0,
        'HTTP Request: %s %s "%s %d %s"',
        ("POST", url, "HTTP/1.1", 200, "OK"),
        None,
    )
    assert MCPOAuthLogFilter().filter(record)
    message = record.getMessage()
    assert "synthetic-gemini-key" not in message
    assert message.endswith('"HTTP/1.1 200 OK"')
