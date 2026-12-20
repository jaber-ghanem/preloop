"""Sealing for the internal calls between the Rust gateway and Python.

The Rust gateway sends each model request to the Python gateway route with
an internal key. When Python reaches a branch Rust can serve natively, it
hands back the upstream request instead of making it, and later Rust asks
Python to *record* what came back. Python keeps no memory between the two
calls, so any replica can answer the second. The per-request state that
``record`` needs travels in a sealed token that Rust hands back unchanged.

The token is encrypted and authenticated (AES-256-GCM). The state includes
the request's authentication snapshot, which can hold a seat OAuth token,
so a token that leaks into a log must reveal nothing.

Both the token key and the internal call key are derived from the
deployment's ``SECRET_KEY``, each under its own label. That adds no new
secret to deploy, and a value made for one purpose is never accepted for the
other.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import enum
import hmac
import importlib
import json
import os
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

INTERNAL_AUTH_HEADER = "x-preloop-gateway-internal"

STATE_TOKEN_VERSION = 1
# A streamed response can stay open for a long time before it is recorded;
# a day bounds replay of a leaked token without cutting off any real stream.
STATE_TOKEN_MAX_AGE_SECONDS = 24 * 60 * 60

_TOKEN_LABEL = b"preloop/gateway-internal/state-token/v1"
_AUTH_LABEL = b"preloop/gateway-internal/call-auth/v1"
_NONCE_BYTES = 12
# Only types defined by this codebase are rebuilt from a token.
_TRUSTED_MODULE_PREFIX = "preloop."


class InvalidStateTokenError(ValueError):
    """The state token is malformed, tampered with or expired."""


class StateEncodingError(TypeError):
    """A value in the state has a type the token cannot carry."""


def _derive(secret_key: str, label: bytes) -> bytes:
    return hmac.digest(secret_key.encode("utf-8"), label, "sha256")


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def internal_auth_value(secret_key: str) -> str:
    """Return the header value an internal caller must present.

    Args:
        secret_key: The deployment's ``SECRET_KEY``.

    Returns:
        The hex-encoded call key for :data:`INTERNAL_AUTH_HEADER`.
    """
    return _derive(secret_key, _AUTH_LABEL).hex()


def is_internal_caller(headers: Mapping[str, str], secret_key: str) -> bool:
    """Whether a request carries the internal call key.

    Args:
        headers: The request headers (case-insensitive mapping).
        secret_key: The deployment's ``SECRET_KEY``.

    Returns:
        True only when the header matches, compared in constant time.
    """
    presented = headers.get(INTERNAL_AUTH_HEADER)
    if not presented:
        return False
    return hmac.compare_digest(
        presented.encode("utf-8"), internal_auth_value(secret_key).encode("ascii")
    )


def _qualified_name(cls: type) -> str:
    return f"{cls.__module__}:{cls.__qualname__}"


def _trusted_class(name: str) -> type:
    module_name, _, qualname = name.partition(":")
    if not module_name.startswith(_TRUSTED_MODULE_PREFIX) or not qualname:
        raise InvalidStateTokenError(f"untrusted type in state token: {name}")
    target: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    if not isinstance(target, type):
        raise InvalidStateTokenError(f"not a type in state token: {name}")
    return target


def encode_value(value: Any) -> Any:
    """Turn a state value into JSON, keeping enough to rebuild its type.

    Args:
        value: The value to encode.

    Returns:
        A JSON-serializable value.

    Raises:
        StateEncodingError: When the value has a type the token cannot carry.
    """
    # Enums first: a str or int enum would otherwise lose its type.
    if isinstance(value, enum.Enum):
        return _encode_enum(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [encode_value(item) for item in value]
    if isinstance(value, dict):
        # A plain dict is kept as is, unless a key could be read as a marker.
        if all(isinstance(key, str) for key in value) and "$t" not in value:
            return {key: encode_value(item) for key, item in value.items()}
        return {
            "$t": "map",
            "v": [[encode_value(k), encode_value(v)] for k, v in value.items()],
        }
    if isinstance(value, tuple):
        return {"$t": "tuple", "v": [encode_value(item) for item in value]}
    if isinstance(value, frozenset):
        return {"$t": "frozenset", "v": [encode_value(item) for item in value]}
    if isinstance(value, set):
        return {"$t": "set", "v": [encode_value(item) for item in value]}
    if isinstance(value, uuid.UUID):
        return {"$t": "uuid", "v": str(value)}
    if isinstance(value, datetime):
        return {"$t": "datetime", "v": value.isoformat()}
    if isinstance(value, date):
        return {"$t": "date", "v": value.isoformat()}
    if isinstance(value, timedelta):
        return {"$t": "timedelta", "v": value.total_seconds()}
    if isinstance(value, Decimal):
        return {"$t": "decimal", "v": str(value)}
    if isinstance(value, bytes):
        return {"$t": "bytes", "v": _b64encode(value)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        cls = type(value)
        if not cls.__module__.startswith(_TRUSTED_MODULE_PREFIX):
            raise StateEncodingError(f"cannot carry {_qualified_name(cls)}")
        return {
            "$t": "dataclass",
            "c": _qualified_name(cls),
            "v": {
                field.name: encode_value(getattr(value, field.name))
                for field in dataclasses.fields(value)
            },
        }
    raise StateEncodingError(
        f"cannot carry {type(value).__module__}.{type(value).__qualname__}"
    )


def _encode_enum(value: enum.Enum) -> Any:
    cls = type(value)
    if not cls.__module__.startswith(_TRUSTED_MODULE_PREFIX):
        raise StateEncodingError(f"cannot carry {_qualified_name(cls)}")
    return {"$t": "enum", "c": _qualified_name(cls), "v": encode_value(value.value)}


def decode_value(value: Any) -> Any:
    """Rebuild a value encoded by :func:`encode_value`.

    Args:
        value: The JSON value.

    Returns:
        The rebuilt value.

    Raises:
        InvalidStateTokenError: When the encoding names an unknown kind or a
            type outside this codebase.
    """
    if isinstance(value, list):
        return [decode_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    kind = value.get("$t")
    if kind is None:
        return {key: decode_value(item) for key, item in value.items()}
    raw: Any = value.get("v")
    if kind == "map":
        return {decode_value(k): decode_value(v) for k, v in raw}
    if kind == "tuple":
        return tuple(decode_value(item) for item in raw)
    if kind == "frozenset":
        return frozenset(decode_value(item) for item in raw)
    if kind == "set":
        return {decode_value(item) for item in raw}
    if kind == "uuid":
        return uuid.UUID(raw)
    if kind == "datetime":
        return datetime.fromisoformat(raw)
    if kind == "date":
        return date.fromisoformat(raw)
    if kind == "timedelta":
        return timedelta(seconds=raw)
    if kind == "decimal":
        return Decimal(raw)
    if kind == "bytes":
        return _b64decode(raw)
    if kind == "enum":
        return _trusted_class(value["c"])(decode_value(raw))
    if kind == "dataclass":
        cls = _trusted_class(value["c"])
        if not dataclasses.is_dataclass(cls):
            raise InvalidStateTokenError(f"not a dataclass: {value['c']}")
        # Restore the recorded field values as they were, without re-running
        # __init__/__post_init__ (frozen dataclasses included).
        instance = object.__new__(cls)
        for name, item in raw.items():
            object.__setattr__(instance, name, decode_value(item))
        return instance
    raise InvalidStateTokenError(f"unknown value kind in state token: {kind}")


def seal_state(
    state: Dict[str, Any], secret_key: str, *, now: Optional[float] = None
) -> str:
    """Encode, encrypt and authenticate the state ``record`` needs.

    Args:
        state: The state; values must be encodable by :func:`encode_value`.
        secret_key: The deployment's ``SECRET_KEY``.
        now: Issue time in seconds since the epoch; defaults to the clock.

    Returns:
        A URL-safe token.

    Raises:
        StateEncodingError: When a value cannot be carried.
    """
    envelope = {
        "v": STATE_TOKEN_VERSION,
        "iat": int(time.time() if now is None else now),
        "state": encode_value(state),
    }
    plaintext = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(_derive(secret_key, _TOKEN_LABEL)).encrypt(
        nonce, plaintext, _TOKEN_LABEL
    )
    return _b64encode(nonce + sealed)


def open_state(
    token: str, secret_key: str, *, now: Optional[float] = None
) -> Dict[str, Any]:
    """Check a sealed token and return the state it carries.

    Args:
        token: A value produced by :func:`seal_state`.
        secret_key: The deployment's ``SECRET_KEY``.
        now: Check time in seconds since the epoch; defaults to the clock.

    Returns:
        The state.

    Raises:
        InvalidStateTokenError: When the token is malformed, was not sealed
            with this key, has an unknown version, or has expired.
    """
    try:
        raw = _b64decode(token)
    except (ValueError, binascii.Error) as exc:
        raise InvalidStateTokenError("malformed state token") from exc
    if len(raw) <= _NONCE_BYTES:
        raise InvalidStateTokenError("malformed state token")
    try:
        plaintext = AESGCM(_derive(secret_key, _TOKEN_LABEL)).decrypt(
            raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], _TOKEN_LABEL
        )
    except InvalidTag as exc:
        raise InvalidStateTokenError(
            "state token was not sealed with this key"
        ) from exc
    try:
        envelope = json.loads(plaintext)
    except ValueError as exc:
        raise InvalidStateTokenError("malformed state token") from exc
    if not isinstance(envelope, dict) or envelope.get("v") != STATE_TOKEN_VERSION:
        raise InvalidStateTokenError("unsupported state token version")
    issued_at = envelope.get("iat")
    if not isinstance(issued_at, int):
        raise InvalidStateTokenError("malformed state token")
    age = (time.time() if now is None else now) - issued_at
    if age > STATE_TOKEN_MAX_AGE_SECONDS:
        raise InvalidStateTokenError("state token expired")
    state = decode_value(envelope.get("state"))
    if not isinstance(state, dict):
        raise InvalidStateTokenError("malformed state token")
    return state


__all__ = [
    "INTERNAL_AUTH_HEADER",
    "InvalidStateTokenError",
    "STATE_TOKEN_MAX_AGE_SECONDS",
    "StateEncodingError",
    "decode_value",
    "encode_value",
    "internal_auth_value",
    "is_internal_caller",
    "open_state",
    "seal_state",
]
