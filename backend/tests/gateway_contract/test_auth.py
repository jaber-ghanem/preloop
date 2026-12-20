"""Bearer auth on the gateway routes, and the error envelope per protocol.

Derived from ``endpoints/test_openai_gateway_embeddings.py``
(``test_gateway_routes_require_a_bearer_token``) and
``endpoints/test_gemini_gateway.py``
(``test_generate_content_returns_gemini_error_for_missing_auth``), checked
here over HTTP with real keys instead of a patched auth dependency.
"""

from __future__ import annotations

import httpx
import pytest

from tests.gateway_contract.fake_upstream import FakeUpstream
from tests.gateway_contract.tenant import Tenant, eventually

ANTHROPIC = {"anthropic-version": "2023-06-01"}


def _openai_auth_error(response: httpx.Response, message: str) -> None:
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["type"] == "authentication_error"
    assert error["message"] == message
    assert error["origin"] == "gateway"


@pytest.mark.covers("A1", "R14")
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic dXNlcjpwYXNz"}],
    ids=["no-header", "not-bearer"],
)
def test_openai_routes_need_a_bearer_token(
    gateway: httpx.Client, upstream: FakeUpstream, headers: dict
) -> None:
    """No bearer token: 401 in OpenAI's envelope, and nothing goes upstream."""
    for response in (
        gateway.get("/openai/v1/models", headers=headers),
        gateway.post(
            "/openai/v1/embeddings",
            headers=headers,
            json={"model": "openai/fixture-model", "input": "hello"},
        ),
    ):
        _openai_auth_error(response, "Missing bearer token")
    assert upstream.received == []


@pytest.mark.covers("A1", "R14")
def test_unknown_expired_and_revoked_keys_are_refused(
    gateway: httpx.Client, tenant: Tenant, upstream: FakeUpstream
) -> None:
    """Keys that don't exist, have expired or were revoked are all a 401.

    Revocation may take effect within a few seconds rather than at once, so
    a gateway may cache a key briefly (the kill switch already allows 5 s).
    """
    tenant.model(alias="openai/fixture-model")
    for token in ("not-a-real-token", tenant.expired_key()):
        _openai_auth_error(
            gateway.get(
                "/openai/v1/models", headers={"Authorization": f"Bearer {token}"}
            ),
            "Invalid authentication credentials",
        )
    token = tenant.key()
    headers = {"Authorization": f"Bearer {token}"}
    assert gateway.get("/openai/v1/models", headers=headers).status_code == 200
    tenant.revoke(token)
    revoked = eventually(
        lambda: gateway.get("/openai/v1/models", headers=headers),
        lambda response: response.status_code != 200,
        timeout=6,
    )
    _openai_auth_error(revoked, "Invalid authentication credentials")
    assert upstream.received == []


@pytest.mark.covers("A1", "R14")
def test_anthropic_routes_answer_in_anthropics_envelope(
    gateway: httpx.Client,
) -> None:
    """Missing or unknown credentials on /anthropic use Anthropic's shape."""
    missing = gateway.get("/anthropic/v1/models", headers=ANTHROPIC)
    invalid = gateway.get(
        "/anthropic/v1/models", headers={**ANTHROPIC, "x-api-key": "not-a-key"}
    )
    assert missing.status_code == 401
    assert missing.json() == {
        "type": "error",
        "error": {
            "type": "authentication_error",
            "message": "Missing API key",
            "origin": "gateway",
        },
    }
    assert invalid.status_code == 401
    assert invalid.json()["type"] == "error"
    assert invalid.json()["error"]["type"] == "authentication_error"


@pytest.mark.covers("A1", "R14")
def test_gemini_routes_answer_in_googles_envelope(gateway: httpx.Client) -> None:
    """Missing credentials on /gemini use the google.rpc error shape."""
    response = gateway.get("/gemini/v1beta/models")
    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "code": 401,
            "message": "Missing API key",
            "status": "UNAUTHENTICATED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "UNAUTHENTICATED",
                    "domain": "preloop.ai",
                    "metadata": {"origin": "gateway"},
                }
            ],
        }
    }


@pytest.mark.covers("A1", "A11")
def test_each_protocol_accepts_its_own_key_placement(
    gateway: httpx.Client, tenant: Tenant
) -> None:
    """One key works as a bearer token, as x-api-key on Anthropic routes and
    as x-goog-api-key or ?key= on Gemini routes."""
    tenant.model(alias="openai/fixture-model")
    token = tenant.key()
    bearer = {"Authorization": f"Bearer {token}"}
    assert gateway.get("/openai/v1/models", headers=bearer).status_code == 200
    for headers in (bearer, {"x-api-key": token}):
        response = gateway.get("/anthropic/v1/models", headers={**ANTHROPIC, **headers})
        assert response.status_code == 200
    for path, headers in (
        ("/gemini/v1beta/models", {"x-goog-api-key": token}),
        (f"/gemini/v1beta/models?key={token}", {}),
        ("/gemini/v1beta/models", bearer),
    ):
        assert gateway.get(path, headers=headers).status_code == 200
