"""Keep OAuth codes, webhook secrets and Gemini query keys out of access logs."""

import logging
import re

from preloop.utils.sentry_filters import (
    redact_flow_webhook_secret,
    redact_gemini_query_key,
    register_private_callback_prefix,
)

_QUERY = re.compile(
    r"(/api/v1/mcp-servers/(?:[^/?\s]+/oauth/authorize|oauth/callback))\?[^\s\"']*"
)


def _scrub(value: str) -> str:
    """Redact OAuth queries, webhook secrets and Gemini keys in one string."""
    return redact_gemini_query_key(
        redact_flow_webhook_secret(_QUERY.sub(r"\1?[redacted]", value))
    )


def _scrub_arg(value: object) -> object:
    """Scrub one log argument, keeping its type unless it carried a secret.

    httpx and httpx2 log the request ``URL`` object, not a string, so a
    string-only check never saw their request lines. Any argument whose text
    changes under scrubbing is replaced by the scrubbed text (they are
    ``%s`` fields); everything else, ``%d`` status codes included, is kept.
    """
    if isinstance(value, str):
        return _scrub(value)
    if isinstance(value, (int, float)) or value is None:
        return value
    text = str(value)
    scrubbed = _scrub(text)
    return value if scrubbed == text else scrubbed


class MCPOAuthLogFilter(logging.Filter):
    """Scrub OAuth query strings and webhook secrets, keeping Uvicorn fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_scrub_arg(value) for value in record.args)
        if isinstance(record.msg, str):
            record.msg = _scrub(record.msg)
        return True


def install_mcp_oauth_privacy() -> None:
    """Installed when routes load, after the ASGI server configures logging."""
    # httpx2 is the MCP SDK v2 transport; its request lines carry URLs too.
    for name in ("uvicorn.access", "httpx", "httpx2"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, MCPOAuthLogFilter) for item in logger.filters):
            logger.addFilter(MCPOAuthLogFilter())
    register_private_callback_prefix("/api/v1/mcp-servers/oauth/")
