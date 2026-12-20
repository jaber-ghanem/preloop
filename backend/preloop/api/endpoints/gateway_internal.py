"""Internal routes the Rust gateway calls on the Python gateway.

Mounted at ``/internal/gateway``, outside the three client prefixes the Rust
gateway forwards, so no client request can reach these routes through it.
Every route answers 404 unless the caller presents the internal key.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from preloop.api.deps import get_budget_enforcer
from preloop.api.endpoints.openai_gateway import (
    _streaming_with_gateway_warnings,
    _with_gateway_warnings,
)
from preloop.config import settings
from preloop.models.db.session import get_db_session
from preloop.services.gateway_internal import (
    InvalidStateTokenError,
    is_internal_caller,
)
from preloop.services.gateway_native_handoff import (
    ACTION_APPEND,
    ACTION_RESPOND,
    ACTION_RETRY,
    RECORD_ACTION_HEADER,
    RecordRequestError,
    restore_request,
)

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)


def _elapsed_seconds(report: Dict[str, Any]) -> float:
    raw = report.get("elapsed_ms")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        raise HTTPException(status_code=400, detail="elapsed_ms must be >= 0")
    return float(raw) / 1000.0


@router.post("/record")
def record_native_call(
    request: Request,
    report: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db_session),
    budget_enforcer: Any = Depends(get_budget_enforcer),
) -> Response:
    """Finish a native upstream call the Rust gateway made.

    The body is what Rust observed (all fields JSON):

    - ``state``: the sealed state from the handoff, or from a retry answer.
    - ``elapsed_ms``: milliseconds since Rust got that state.
    - ``first_byte_unix``: when the first upstream body byte arrived, if any.
    - ``phase: "response"``: the upstream answered (``upstream: {status,
      headers, body}``) or failed (``transport_error``, ``message``). For a
      stream, only an opening failure is reported this way.
    - ``phase: "stream"``: a relayed stream ended. ``frames`` holds the SSE
      frames relayed, ``terminal_sent`` whether the terminal event reached
      the client, ``ended`` one of ``complete``, ``upstream_error`` (with
      ``error: {transport_error, message}``) or ``client_gone``.

    The ``x-preloop-gateway-record`` header names what Rust does next:
    ``retry`` (body ``{delay_s, state}``), ``respond`` (the body is the
    client's whole response), ``append`` (the body is SSE to add to the
    client stream) or ``done``.
    """
    if not is_internal_caller(request.headers, settings.security.secret_key):
        raise HTTPException(status_code=404, detail="Not Found")
    token = report.get("state")
    if not isinstance(token, str):
        raise HTTPException(status_code=400, detail="state is required")
    elapsed = _elapsed_seconds(report)
    try:
        restored = restore_request(
            token,
            db=db,
            budget_enforcer=budget_enforcer,
            elapsed_since_handoff_s=elapsed,
        )
    except InvalidStateTokenError as exc:
        logger.warning("Gateway record refused a state token: %s", exc)
        raise HTTPException(status_code=400, detail="invalid state") from exc
    service = restored.service
    try:
        answer = service.record_native_responses(
            restored, report, elapsed_since_handoff_s=elapsed
        )
    except RecordRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    action_header = {RECORD_ACTION_HEADER: answer.action}
    if answer.action == ACTION_RETRY:
        return JSONResponse(content=answer.json_body, headers=action_header)
    if answer.action == ACTION_APPEND:
        return Response(
            content="".join(answer.append or []),
            media_type="text/event-stream",
            headers=action_header,
        )
    if answer.action != ACTION_RESPOND:
        return Response(status_code=204, headers=action_header)
    if answer.stream is not None:
        streamed = _streaming_with_gateway_warnings(answer.stream, service)
        streamed.headers.update(action_header)
        return streamed
    if answer.served:
        rendered = _with_gateway_warnings(answer.json_body, service)
        served: Response = (
            rendered
            if isinstance(rendered, Response)
            else JSONResponse(content=rendered)
        )
        served.headers.update(action_header)
        return served
    return JSONResponse(
        status_code=answer.status_code,
        content=answer.json_body,
        headers={**answer.headers, **action_header},
    )
