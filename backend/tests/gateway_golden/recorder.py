"""Drive one fixture case end to end and produce its recorded document.

Recording and replaying share this code path on purpose. ``record_case``
always produces a live ``Fixture``; the caller either writes it to disk
(``PRELOOP_RECORD_GATEWAY_GOLDEN=1``) or compares it against the stored one.
A fixture can therefore never describe an interaction the recorder is unable
to reproduce, which is the usual way a golden corpus rots.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from . import effects
from .corpus import (
    REQUEST_HEADER_ALLOWLIST,
    Fixture,
    filter_headers,
)
from .normalize import Normalizer
from .sse import frames_to_json, parse_sse
from .upstream import GoldenUpstream, UpstreamScript

#: Opt-in switch. Absent, the suite replays and asserts.
RECORD_ENV_VAR = "PRELOOP_RECORD_GATEWAY_GOLDEN"

#: Stand-in written to the fixture in place of the live bearer token.
BEARER_PLACEHOLDER = "<bearer:api_key>"


def recording_enabled() -> bool:
    """Return whether fixtures should be (re)written this run."""
    return os.getenv(RECORD_ENV_VAR, "").strip().lower() in {"1", "true", "yes"}


@dataclass
class SeedSpec:
    """How to set the account up before the request.

    Attributes:
        alias: Gateway alias the request resolves through.
        provider_name: Provider the model routes to.
        model_identifier: Upstream model name.
        gateway_meta: Extra ``meta_data.gateway`` keys, e.g. ``responses_api``.
        principal: ``runtime_principal`` block on the minted key.
        point_at_upstream: Whether to seed the loopback base URL as the
            model's ``api_endpoint``. False for cases that must not dispatch.
    """

    alias: str = "golden/openai-chat"
    provider_name: str = "openai"
    model_identifier: str = "gpt-4o-mini"
    gateway_meta: dict[str, Any] = field(default_factory=dict)
    principal: dict[str, Any] | None = None
    point_at_upstream: bool = True

    def to_json(self) -> dict[str, Any]:
        """Return the fixture-file representation of this seed."""
        return {
            "alias": self.alias,
            "provider_name": self.provider_name,
            "model_identifier": self.model_identifier,
            "gateway_meta": self.gateway_meta,
            "principal": self.principal,
            "point_at_upstream": self.point_at_upstream,
        }


@dataclass
class RequestSpec:
    """The client request to issue.

    ``headers`` is written to the fixture verbatim, so it carries
    ``<bearer:api_key>`` rather than a live token; the recorder substitutes
    the real credential only when sending.
    """

    method: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
    stream: bool = False

    def to_json(self) -> dict[str, Any]:
        """Return the fixture-file representation of this request."""
        return {
            "method": self.method,
            "path": self.path,
            "headers": dict(sorted(self.headers.items())),
            "body": self.body,
            "stream": self.stream,
        }


@dataclass
class FixtureCase:
    """A complete recordable case.

    Attributes:
        id: The reserved ``gf.*`` id.
        matrix_rows: Matrix rows this case proves.
        description: What the case covers.
        seed: Account/model setup.
        request: The client request.
        script: Callback that declares the upstream's scripted replies.
    """

    id: str
    matrix_rows: list[str]
    description: str
    seed: SeedSpec
    request: RequestSpec
    script: Callable[[UpstreamScript], None] = lambda _script: None


def materialize_headers(headers: dict[str, str], token: str) -> dict[str, str]:
    """Replace credential placeholders with the live value for sending."""
    return {
        name: value.replace(BEARER_PLACEHOLDER, f"Bearer {token}")
        for name, value in headers.items()
    }


def record_case(
    case: FixtureCase,
    *,
    client: TestClient,
    db: Session,
    account_id: Any,
    token: str,
    upstream: GoldenUpstream,
    revision: str,
    asgi_spec_version: str,
    credentials: dict[str, str] | None = None,
) -> Fixture:
    """Issue the case's request and capture everything it touched.

    Args:
        case: The case to run.
        client: Test client bound to the real gateway app.
        db: Session owning the test transaction.
        account_id: Account the side-effect projection reads.
        token: Live bearer token substituted into the request headers.
        upstream: The running loopback upstream, already scripted.
        revision: Source revision to stamp on the document.
        asgi_spec_version: Which streaming branch this client exercises.
        credentials: Secret value -> placeholder, applied to the headers
            the gateway forwarded upstream so no key material is written.

    Returns:
        The recorded fixture, fully normalized.
    """
    sent_headers = materialize_headers(case.request.headers, token)
    status, headers, body_bytes = _issue(client, case.request, sent_headers)

    normalizer = Normalizer(upstream_base_url=upstream.base_url)
    gateway_response: dict[str, Any] = {
        "status": status,
        "headers": normalizer.normalize(filter_headers(headers)),
    }
    if _is_sse(headers):
        gateway_response["sse_frames"] = normalizer.normalize(
            frames_to_json(parse_sse(body_bytes))
        )
    else:
        gateway_response["body"] = normalizer.normalize(_decode(body_bytes))

    return Fixture(
        id=case.id,
        matrix_rows=list(case.matrix_rows),
        description=case.description,
        recorded_at_revision=revision,
        asgi_spec_version=asgi_spec_version,
        seed=case.seed.to_json(),
        client_request=case.request.to_json(),
        upstream_exchange=_capture_upstream(
            upstream, normalizer, credentials=credentials or {}
        ),
        gateway_response=gateway_response,
        db_effects=normalizer.normalize(effects.collect(db, account_id)),
    )


def _issue(
    client: TestClient, request: RequestSpec, headers: dict[str, str]
) -> tuple[int, Any, bytes]:
    """Send the request, returning status, headers and the raw body."""
    if request.stream:
        with client.stream(
            request.method,
            request.path,
            headers=headers,
            json=request.body,
        ) as response:
            # Read raw bytes rather than ``.text`` so blank-line framing,
            # ``event:`` names and the terminal frame all survive.
            chunks = list(response.iter_bytes())
            return response.status_code, response.headers, b"".join(chunks)
    response = client.request(
        request.method, request.path, headers=headers, json=request.body
    )
    return response.status_code, response.headers, response.content


def _is_sse(headers: Any) -> bool:
    return "text/event-stream" in str(headers.get("content-type", "")).lower()


def _decode(body: bytes) -> Any:
    if not body:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body.decode("utf-8", "replace")


def _capture_upstream(
    upstream: GoldenUpstream,
    normalizer: Normalizer,
    *,
    credentials: dict[str, str],
) -> dict[str, Any]:
    """Return the normalized record of what the gateway forwarded.

    Which credential the gateway chose is contract (matrix A9 records it as
    ``upstream_credential_type``), so the header is kept — but the material
    is swapped for a placeholder. A corpus file is a checked-in artifact and
    must never carry key-shaped text, synthetic or not.
    """
    forwarded = [
        {
            "method": captured.method,
            "path": captured.path,
            "headers": _mask_credentials(
                filter_headers(captured.headers, REQUEST_HEADER_ALLOWLIST),
                credentials,
            ),
            "body": captured.body,
        }
        for captured in upstream.requests
    ]
    return {"requests": normalizer.normalize(forwarded)}


def _mask_credentials(
    headers: dict[str, str], credentials: dict[str, str]
) -> dict[str, str]:
    masked: dict[str, str] = {}
    for name, value in headers.items():
        for secret, placeholder in credentials.items():
            if secret and secret in value:
                value = value.replace(secret, placeholder)
        masked[name] = value
    return masked
