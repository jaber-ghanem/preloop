"""Model listing on the three protocols (inventory rows R1, R7, R8, R9).

Derived from ``endpoints/test_openai_gateway.py``
(``test_list_models_endpoint_returns_gateway_models``),
``endpoints/test_anthropic_gateway_trusted_upstream.py`` (models shape) and
``endpoints/test_gemini_gateway.py`` (list and get).
"""

from __future__ import annotations

import time
from typing import Callable

import httpx
import pytest


from tests.gateway_contract.fake_upstream import FakeUpstream
from tests.gateway_contract.gateway import ServedBy
from tests.gateway_contract.tenant import Tenant, eventually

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


@pytest.mark.covers("R1", "M1", "M9")
def test_openai_models_lists_the_accounts_enabled_aliases(
    gateway: httpx.Client, token: str, upstream: FakeUpstream, served_by: ServedBy
) -> None:
    """Enabled aliases of the caller's account only, in OpenAI's list shape."""
    response = gateway.get(
        "/openai/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    served_by(response, "rust")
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


@pytest.mark.covers("R8", "M3")
def test_gemini_models_strips_the_provider_prefix(
    gateway: httpx.Client, token: str, served_by: ServedBy
) -> None:
    """Gemini names are ``models/<alias without provider>``."""
    response = gateway.get("/gemini/v1beta/models", headers={"x-goog-api-key": token})
    served_by(response, "rust")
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
    gateway: httpx.Client, token: str, name: str, served_by: ServedBy
) -> None:
    """One model by its public or provider-qualified name."""
    response = gateway.get(
        f"/gemini/v1beta/models/{name}", headers={"x-goog-api-key": token}
    )
    served_by(response, "rust")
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


LISTINGS: list[tuple[str, Callable[[str], dict[str, str]]]] = [
    ("/openai/v1/models", lambda t: {"Authorization": f"Bearer {t}"}),
    ("/anthropic/v1/models", lambda t: {**ANTHROPIC, "x-api-key": t}),
    ("/gemini/v1beta/models", lambda t: {"x-goog-api-key": t}),
]


def _listed(response: httpx.Response) -> list[str]:
    """Aliases (OpenAI, Anthropic) or public names (Gemini) in a listing."""
    assert response.status_code == 200, response.text
    body = response.json()
    if "models" in body and "data" not in body:
        return sorted(m["name"].removeprefix("models/") for m in body["models"])
    return sorted(item["id"] for item in body["data"])


@pytest.mark.covers("M6", "R1", "R7", "R8")
@pytest.mark.parametrize(
    "allowed",
    [
        ["openai/fixture-model"],
        ["fixture-model"],
        ["Contract model openai/fixture-model"],
        [" openai/fixture-model ", None, 3],
    ],
    ids=["alias", "bare-tail", "display-name", "trimmed-and-non-strings"],
)
def test_the_keys_allowed_models_filter_every_listing(
    gateway: httpx.Client,
    tenant: Tenant,
    token: str,
    allowed: list,
    served_by: ServedBy,
) -> None:
    """A key's ``allowed_models`` hides every other model, whichever way an
    entry names the model."""
    tenant.allow_models_for_key(token, allowed)
    for path, headers in LISTINGS:
        response = gateway.get(path, headers=headers(token))
        served_by(response, "rust")
        expected = (
            ["fixture-model"] if path.startswith("/gemini") else ["openai/fixture-model"]
        )
        assert _listed(response) == expected


@pytest.mark.covers("M6")
def test_an_allowlist_with_no_usable_entry_restricts_nothing(
    gateway: httpx.Client, tenant: Tenant, token: str
) -> None:
    """Only non-strings and blanks: the same as no allowlist."""
    tenant.allow_models_for_key(token, [None, "  ", 7])
    response = gateway.get(
        "/openai/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    assert _ids(response) == ["openai/fixture-model", "openai/second-model"]


@pytest.mark.covers("M5", "R1", "R7")
def test_a_subscription_bound_model_is_hidden_from_a_plain_key(
    gateway: httpx.Client, tenant: Tenant, token: str, served_by: ServedBy
) -> None:
    """A Claude Code subscription model is only for its bound agent."""
    bound = tenant.model(
        alias="anthropic/claude-bound", provider="anthropic", identifier="claude-bound"
    )
    tenant.bind_to_subscription(bound)
    for path, headers in LISTINGS[:2]:
        response = gateway.get(path, headers=headers(token))
        served_by(response, "rust")
        assert "anthropic/claude-bound" not in _listed(response)


@pytest.mark.covers("M9")
def test_an_alias_falls_back_to_provider_and_identifier(
    gateway: httpx.Client, tenant: Tenant, token: str
) -> None:
    """A model with no configured alias answers to ``provider/identifier``."""
    tenant.model(alias="", identifier="no-alias-model")
    response = gateway.get(
        "/openai/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    assert "openai/no-alias-model" in _ids(response)


@pytest.mark.covers("A1", "A7")
def test_an_inactive_owner_cannot_list(
    gateway: httpx.Client, tenant: Tenant, token: str
) -> None:
    """A key whose owner was deactivated is refused on every protocol."""
    tenant.deactivate_owner()
    for path, headers in LISTINGS:
        response = eventually(
            lambda: gateway.get(path, headers=headers(token)),
            lambda r: r.status_code != 200,
            timeout=6,
        )
        assert response.status_code == 401


@pytest.mark.covers("A1")
def test_using_a_key_records_when_it_was_last_used(
    gateway: httpx.Client, tenant: Tenant, token: str
) -> None:
    """Each use moves the key's ``last_used_at`` forward."""
    assert tenant.key_row(token).last_used_at is None
    gateway.get("/openai/v1/models", headers={"Authorization": f"Bearer {token}"})
    first = eventually(
        lambda: tenant.key_row(token).last_used_at, lambda value: value is not None
    )
    assert first is not None
    time.sleep(0.05)
    gateway.get("/anthropic/v1/models", headers={**ANTHROPIC, "x-api-key": token})
    second = eventually(
        lambda: tenant.key_row(token).last_used_at,
        lambda value: value is not None and value > first,
    )
    assert second is not None and second > first


@pytest.mark.covers("R1", "A7")
@pytest.mark.parametrize(
    "context",
    [
        {"runtime_principal": {"type": "opencode", "id": "op-1", "name": "opencode"}},
        {"flow_execution_id": "00000000-0000-4000-8000-000000000001"},
    ],
    ids=["runtime-principal", "flow-execution"],
)
def test_keys_with_runtime_context_still_list(
    gateway: httpx.Client,
    tenant: Tenant,
    context: dict,
    served_by: ServedBy,
) -> None:
    """Keys that carry runtime context list the same models. The Rust
    gateway forwards them to Python until that context is ported."""
    tenant.model(alias="openai/fixture-model")
    token = tenant.key(context_data=context)
    response = gateway.get(
        "/openai/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    served_by(response, "python")
    assert _ids(response) == ["openai/fixture-model"]


@pytest.mark.covers("R1")
def test_a_codex_client_version_without_an_agent_lists_as_usual(
    gateway: httpx.Client, token: str, served_by: ServedBy
) -> None:
    """``client_version`` only changes the answer for a managed agent; the
    Rust gateway forwards it to Python."""
    response = gateway.get(
        "/openai/v1/models?client_version=1.2.3",
        headers={"Authorization": f"Bearer {token}"},
    )
    served_by(response, "python")
    assert _ids(response) == ["openai/fixture-model", "openai/second-model"]
