"""Model listing on the three protocols (inventory rows R1, R7, R8, R9).

Derived from ``endpoints/test_openai_gateway.py``
(``test_list_models_endpoint_returns_gateway_models``),
``endpoints/test_anthropic_gateway_trusted_upstream.py`` (models shape) and
``endpoints/test_gemini_gateway.py`` (list and get).
"""

from __future__ import annotations

from typing import Callable

import httpx
import pytest

from tests.gateway_contract.fake_upstream import FakeUpstream
from tests.gateway_contract.tenant import Tenant

ANTHROPIC = {"anthropic-version": "2023-06-01"}


def _ids(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return sorted(item["id"] for item in response.json()["data"])


@pytest.fixture
def token(tenant: Tenant, make_tenant: Callable[[], Tenant]) -> str:
    """A key for an account with two enabled models and a disabled one,
    next to another account whose model must not show."""
    tenant.model(alias="openai/fixture-model")
    tenant.model(alias="openai/second-model", identifier="second-model")
    tenant.model(alias="openai/disabled-model", enabled=False)
    other = make_tenant()
    other.model(alias="openai/other-account-model")
    return tenant.key()


@pytest.mark.covers("R1")
def test_openai_models_lists_the_accounts_enabled_aliases(
    gateway: httpx.Client, token: str, upstream: FakeUpstream
) -> None:
    """Enabled aliases of the caller's account only, in OpenAI's list shape."""
    response = gateway.get(
        "/openai/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    assert _ids(response) == ["openai/fixture-model", "openai/second-model"]
    body = response.json()
    assert body["object"] == "list"
    for item in body["data"]:
        assert item["object"] == "model"
        assert item["owned_by"] == "preloop"
        assert isinstance(item["created"], int)
    # Codex reads ``models``: the same entries.
    assert sorted(item["id"] for item in body["models"]) == _ids(response)
    assert upstream.received == []


@pytest.mark.covers("R7")
def test_anthropic_models_lists_them_in_anthropics_shape(
    gateway: httpx.Client, token: str
) -> None:
    """Anthropic's page shape: data, has_more, first_id and last_id."""
    response = gateway.get(
        "/anthropic/v1/models", headers={**ANTHROPIC, "x-api-key": token}
    )
    assert _ids(response) == ["openai/fixture-model", "openai/second-model"]
    body = response.json()
    assert body["has_more"] is False
    ids = [item["id"] for item in body["data"]]
    assert body["first_id"] == ids[0]
    assert body["last_id"] == ids[-1]
    for item in body["data"]:
        assert item["type"] == "model"
        assert isinstance(item["display_name"], str) and item["display_name"]
        assert item["created_at"].endswith("Z")


@pytest.mark.covers("R8")
def test_gemini_models_strips_the_provider_prefix(
    gateway: httpx.Client, token: str
) -> None:
    """Gemini names are ``models/<alias without provider>``."""
    response = gateway.get("/gemini/v1beta/models", headers={"x-goog-api-key": token})
    assert response.status_code == 200
    models = response.json()["models"]
    assert sorted(m["name"] for m in models) == [
        "models/fixture-model",
        "models/second-model",
    ]
    for model in models:
        assert model["supportedGenerationMethods"] == [
            "generateContent",
            "streamGenerateContent",
        ]
        assert model["displayName"] == model["name"].removeprefix("models/")


@pytest.mark.covers("R9", "R14")
@pytest.mark.parametrize("name", ["fixture-model", "openai/fixture-model"])
def test_gemini_get_model_by_public_or_qualified_name(
    gateway: httpx.Client, token: str, name: str
) -> None:
    """One model by its public or provider-qualified name."""
    response = gateway.get(
        f"/gemini/v1beta/models/{name}", headers={"x-goog-api-key": token}
    )
    assert response.status_code == 200
    assert response.json()["name"] == "models/fixture-model"


@pytest.mark.covers("R9", "R14")
@pytest.mark.parametrize(
    "name", ["no-such-model", "other-account-model", "disabled-model"]
)
def test_gemini_get_unknown_model_is_a_google_404(
    gateway: httpx.Client, token: str, name: str
) -> None:
    """Unknown, disabled and other accounts' models are all not found."""
    response = gateway.get(
        f"/gemini/v1beta/models/{name}", headers={"x-goog-api-key": token}
    )
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == 404
    assert error["status"] == "NOT_FOUND"
