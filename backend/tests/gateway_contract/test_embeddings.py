"""``POST /openai/v1/embeddings`` (inventory row R4).

Derived from ``endpoints/test_openai_gateway_embeddings.py``. The mocks of
LiteLLM there become a fake provider here: the tests check what the gateway
sent upstream and the usage row it wrote, not which Python function ran.
"""

from __future__ import annotations

from typing import Callable

import httpx
import pytest

from preloop.models.crud import crud_account_halt
from tests.gateway_contract.fake_upstream import Answer, FakeUpstream
from tests.gateway_contract.tenant import Tenant, eventually

URL = "/openai/v1/embeddings"
UPSTREAM = "/v1/embeddings"


def _call(gateway: httpx.Client, token: str, **body: object) -> httpx.Response:
    return gateway.post(
        URL,
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "openai/fixture-model", "input": "hello", **body},
    )


def _rows(tenant: Tenant, count: int) -> list:
    """Usage is written in the background: wait for ``count`` rows."""
    return eventually(lambda: tenant.usage(URL), lambda rows: len(rows) >= count)


@pytest.mark.covers("R4")
def test_vectors_come_back_and_one_usage_row_names_key_and_model(
    gateway: httpx.Client, tenant: Tenant, upstream: FakeUpstream
) -> None:
    """Vectors from upstream, one priced usage row, and its id in a header."""
    model_id = tenant.model(
        alias="openai/fixture-model",
        pricing={"input_price_per_1k": 0.5, "output_price_per_1k": 1.0},
    )
    token = tenant.key()
    upstream.script(
        UPSTREAM,
        Answer(
            json={
                "object": "list",
                "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]},
                    {"object": "embedding", "index": 1, "embedding": [0.3, 0.4]},
                ],
                "model": "fixture-model",
                "usage": {"prompt_tokens": 11, "total_tokens": 11},
            }
        ),
    )

    response = _call(gateway, token, input=["first", "second"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "list"
    assert [item["embedding"] for item in body["data"]] == [[0.1, 0.2], [0.3, 0.4]]
    assert body["model"] == "openai/fixture-model"
    assert body["usage"]["prompt_tokens"] == 11
    assert body["usage"]["total_tokens"] == 11

    [sent] = upstream.requests_to(UPSTREAM)
    assert sent.json == {"model": "fixture-model", "input": ["first", "second"]}
    assert sent.headers["authorization"] == "Bearer example-provider-key"
    assert token not in str(sent.headers)

    [row] = _rows(tenant, 1)
    assert str(row.id) == response.headers["x-preloop-usage-id"]
    assert row.status_code == 200
    assert row.ai_model_id == model_id
    assert row.api_key_id is not None
    assert row.auth_subject_type == "api_key"
    assert row.model_alias == "openai/fixture-model"
    assert row.provider_name == "openai"
    assert row.prompt_tokens == 11
    assert row.total_tokens == 11
    assert row.meta_data["endpoint_kind"] == "embeddings"
    assert row.cost_source == "model_config"
    assert row.estimated_cost == pytest.approx(11 / 1000 * 0.5)
    assert row.currency == "USD"


@pytest.mark.covers("R4", "R14")
@pytest.mark.parametrize(
    "body,message",
    [
        ({"stream": True}, "does not support stream=true"),
        ({"input": ""}, "non-empty string or list"),
        ({"input": []}, "non-empty string or list"),
    ],
    ids=["stream", "empty-string", "empty-list"],
)
def test_bad_requests_are_400_before_any_upstream_call(
    gateway: httpx.Client,
    tenant: Tenant,
    upstream: FakeUpstream,
    body: dict,
    message: str,
) -> None:
    """stream=true and an empty input are refused without a call or a row."""
    tenant.model(alias="openai/fixture-model")
    response = _call(gateway, tenant.key(), **body)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert message in error["message"]
    assert upstream.received == []
    assert tenant.usage(URL) == []


@pytest.mark.covers("R4", "R14")
def test_another_accounts_model_is_not_found(
    gateway: httpx.Client,
    tenant: Tenant,
    make_tenant: Callable[[], Tenant],
    upstream: FakeUpstream,
) -> None:
    """A model of another account is a 404, with no call and no row."""
    other = make_tenant()
    other.model(alias="openai/other-account-model")
    response = _call(gateway, tenant.key(), model="openai/other-account-model")
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "not_found_error"
    assert upstream.received == []
    assert other.usage(URL) == []
    assert tenant.usage(URL) == []


@pytest.mark.covers("R4")
def test_a_transient_upstream_failure_is_retried(
    gateway: httpx.Client, tenant: Tenant, upstream: FakeUpstream
) -> None:
    """A 500 from the provider is retried; the client sees the success and
    one usage row is written."""
    tenant.model(alias="openai/fixture-model")
    upstream.script(UPSTREAM, Answer(status=500, json={"error": {"message": "boom"}}))
    response = _call(gateway, tenant.key())
    assert response.status_code == 200
    assert len(upstream.requests_to(UPSTREAM)) == 2
    [row] = _rows(tenant, 1)
    assert row.status_code == 200


@pytest.mark.covers("R4", "R14")
def test_an_upstream_client_error_is_passed_on_and_recorded(
    gateway: httpx.Client, tenant: Tenant, upstream: FakeUpstream
) -> None:
    """A provider 400 is not retried. The client gets it in OpenAI's envelope,
    marked as coming from the upstream, and a usage row records it."""
    tenant.model(alias="openai/fixture-model")
    upstream.script(
        UPSTREAM,
        Answer(
            status=400,
            json={"error": {"message": "bad input", "type": "invalid_request_error"}},
        ),
    )
    response = _call(gateway, tenant.key())
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["origin"] == "upstream"
    assert error["upstream_status"] == 400
    assert error["provider"] == "openai"
    assert "bad input" in error["message"]
    assert len(upstream.requests_to(UPSTREAM)) == 1
    [row] = _rows(tenant, 1)
    assert row.status_code == 400
    assert row.meta_data["endpoint_kind"] == "embeddings"


@pytest.mark.covers("R4", "R14")
def test_a_halted_account_is_refused_and_recorded(
    gateway: httpx.Client, tenant: Tenant, upstream: FakeUpstream
) -> None:
    """With the gateway kill switch on, calls get a 403 and a kill_switch row.

    The switch may take up to its cache lifetime (5 s) to reach the gateway.
    """
    tenant.model(alias="openai/fixture-model")
    token = tenant.key()
    with tenant.db() as db:
        crud_account_halt.set_scopes(
            db,
            account_id=tenant.account_id,
            scopes=["gateway"],
            active=True,
            user_id=None,
            reason="contract test",
        )
    response = eventually(
        lambda: _call(gateway, token),
        lambda response: response.status_code == 403,
        timeout=8,
    )
    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "preloop_account_halted"
    assert "kill switch" in error["message"].lower()
    rows = _rows(tenant, 1)
    halted = [row for row in rows if row.status_code == 403]
    assert halted, rows
    assert halted[-1].error_class == "kill_switch"
    assert halted[-1].meta_data["endpoint_kind"] == "embeddings"
