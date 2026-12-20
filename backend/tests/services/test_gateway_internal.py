"""Sealing for the Rust gateway's internal handoff and record calls."""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from preloop.services.claude_profile import SeatProfile
from preloop.services.gateway_execution import (
    GatewayApiKeySnapshot,
    GatewayUserSnapshot,
)
from preloop.services.gateway_internal import (
    INTERNAL_AUTH_HEADER,
    STATE_TOKEN_MAX_AGE_SECONDS,
    InvalidStateTokenError,
    StateEncodingError,
    decode_value,
    encode_value,
    internal_auth_value,
    is_internal_caller,
    open_state,
    seal_state,
)
from preloop.services.model_gateway_auth import ModelGatewayAuthContext

SECRET = "test-secret-not-for-production"
OTHER_SECRET = "another-test-secret"
NOW = 1_800_000_000.0


@dataclass(frozen=True)
class _Foreign:
    value: int


class _ForeignEnum(enum.Enum):
    A = "a"


def _auth_snapshot() -> ModelGatewayAuthContext:
    return ModelGatewayAuthContext(
        token="",
        user=GatewayUserSnapshot(id=uuid.uuid4(), account_id=uuid.uuid4()),
        api_key=GatewayApiKeySnapshot(
            id=uuid.uuid4(),
            account_id=uuid.uuid4(),
            user_id=None,
            name="ci key",
            context_json="{}",
            scopes=("model:invoke",),
        ),
        seat_oauth_token="seat-token-placeholder",
        seat_profile=SeatProfile(
            account_uuid="acct", email="jane@example.com", organization_uuid="org"
        ),
    )


def test_state_round_trips_with_types() -> None:
    state = {
        "auth": _auth_snapshot(),
        "ids": frozenset({"a", "b"}),
        "pair": ("x", 1),
        "seen": {uuid.UUID(int=1)},
        "at": datetime(2026, 12, 20, tzinfo=timezone.utc),
        "cost": Decimal("0.0125"),
        "by_id": {uuid.UUID(int=2): 3},
        "marker_key": {"$t": "not a marker"},
        "plain": {"nested": [1, 2.5, None, True]},
    }
    token = seal_state(state, SECRET, now=NOW)
    assert open_state(token, SECRET, now=NOW + 1) == state


def test_token_hides_the_state() -> None:
    token = seal_state({"auth": _auth_snapshot()}, SECRET, now=NOW)
    for secret_text in ("seat-token-placeholder", "jane@example.com", "ci key"):
        assert secret_text not in token


def test_token_sealed_with_another_secret_is_refused() -> None:
    token = seal_state({"a": 1}, OTHER_SECRET, now=NOW)
    with pytest.raises(InvalidStateTokenError, match="not sealed"):
        open_state(token, SECRET, now=NOW)


def test_tampered_token_is_refused() -> None:
    token = seal_state({"account": "acct-1"}, SECRET, now=NOW)
    flipped = token[:-2] + ("A" if token[-2] != "A" else "B") + token[-1]
    with pytest.raises(InvalidStateTokenError):
        open_state(flipped, SECRET, now=NOW)


@pytest.mark.parametrize("token", ["", "abc", "a.b", "!!!", "A" * 20])
def test_malformed_tokens_are_refused(token: str) -> None:
    with pytest.raises(InvalidStateTokenError):
        open_state(token, SECRET, now=NOW)


def test_expired_token_is_refused() -> None:
    token = seal_state({"a": 1}, SECRET, now=NOW)
    assert open_state(token, SECRET, now=NOW + STATE_TOKEN_MAX_AGE_SECONDS)
    with pytest.raises(InvalidStateTokenError, match="expired"):
        open_state(token, SECRET, now=NOW + STATE_TOKEN_MAX_AGE_SECONDS + 1)


def test_types_outside_the_codebase_are_not_carried() -> None:
    with pytest.raises(StateEncodingError):
        encode_value(_Foreign(1))
    with pytest.raises(StateEncodingError):
        encode_value(object())
    with pytest.raises(StateEncodingError):
        encode_value(_ForeignEnum.A)


def test_decoding_refuses_types_outside_the_codebase() -> None:
    for name in ("os:system", "builtins:dict", "tests.x:Y"):
        with pytest.raises(InvalidStateTokenError):
            decode_value({"$t": "dataclass", "c": name, "v": {}})
    with pytest.raises(InvalidStateTokenError):
        decode_value(
            {
                "$t": "dataclass",
                "c": "preloop.services.gateway_internal:encode_value",
                "v": {},
            }
        )
    with pytest.raises(InvalidStateTokenError):
        decode_value({"$t": "nope", "v": 1})


def test_call_key_check() -> None:
    good = {INTERNAL_AUTH_HEADER: internal_auth_value(SECRET)}
    assert is_internal_caller(good, SECRET)
    assert not is_internal_caller(good, OTHER_SECRET)
    assert not is_internal_caller({}, SECRET)
    assert not is_internal_caller({INTERNAL_AUTH_HEADER: ""}, SECRET)
    assert not is_internal_caller({INTERNAL_AUTH_HEADER: "0" * 64}, SECRET)
