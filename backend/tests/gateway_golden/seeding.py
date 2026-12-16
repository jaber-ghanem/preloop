"""Shared setup for gateway tests: accounts, credentials and gateway models.

Roughly fourteen near-identical ``_create_gateway_model`` helpers exist across
``tests/endpoints`` and ``tests/services``, each spelling the same
``meta_data.gateway`` block slightly differently. The corpus needs one
definition, because a fixture's ``seed`` block has to be replayable byte for
byte, and a recorder that disagrees with the suite about what "a gateway
model" is would record contracts nobody else exercises.

Everything here goes through ``preloop.models.crud`` per ``AGENTS.md``.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from preloop.models.crud import crud_ai_model, crud_api_key

#: Alias used by fixtures that do not care which alias they resolve through.
DEFAULT_ALIAS = "golden/openai-chat"


def seed_gateway_model(
    db: Session,
    account_id: UUID | str,
    *,
    alias: str = DEFAULT_ALIAS,
    provider_name: str = "openai",
    model_identifier: str = "gpt-4o-mini",
    api_endpoint: str | None = None,
    is_default: bool = False,
    gateway_meta: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
    api_key: str | None = "golden-upstream-key",
) -> Any:
    """Create a gateway-enabled ``AIModel`` resolvable by ``alias``.

    Args:
        db: The session owning the test transaction.
        account_id: Account the model belongs to.
        alias: Value clients send as the request ``model`` field.
        provider_name: Provider the gateway routes to.
        model_identifier: Upstream model name.
        api_endpoint: Base URL, normally the loopback upstream's.
        is_default: Whether this is the account default model.
        gateway_meta: Extra keys merged into ``meta_data.gateway``, for
            example ``{"responses_api": "native"}``.
        extra_meta: Extra top-level ``meta_data`` keys.
        api_key: Stored credential. Present so the "credentials configured"
            guard passes; the loopback upstream ignores it.

    Returns:
        The created ``AIModel`` row.
    """
    meta: dict[str, Any] = {
        "gateway": {
            "enabled": True,
            "model_alias": alias,
            "provider_adapter": "preloop",
            **(gateway_meta or {}),
        }
    }
    if extra_meta:
        meta.update(extra_meta)
    return crud_ai_model.create_with_account(
        db=db,
        obj_in={
            "name": f"Golden gateway model {alias}",
            "provider_name": provider_name,
            "model_identifier": model_identifier,
            "api_key": api_key,
            "api_endpoint": api_endpoint,
            "is_default": is_default,
            "meta_data": meta,
        },
        account_id=str(account_id),
    )


def mint_runtime_token(
    db: Session,
    account_id: UUID | str,
    user_id: UUID | str,
    *,
    name: str = "Golden corpus runtime token",
    principal: dict[str, Any] | None = None,
    context_extra: dict[str, Any] | None = None,
) -> tuple[Any, str]:
    """Mint a real runtime API key so the production auth chain runs.

    Args:
        db: The session owning the test transaction.
        account_id: Account the key belongs to.
        user_id: Owning user.
        name: Key name.
        principal: ``context_data.runtime_principal`` block, if any.
        context_extra: Further ``context_data`` keys.

    Returns:
        A ``(api_key_row, bearer_token)`` pair.
    """
    context_data: dict[str, Any] = {}
    if principal is not None:
        context_data["runtime_principal"] = principal
    if context_extra:
        context_data.update(context_extra)
    return crud_api_key.create_runtime_key(
        db,
        name=name,
        account_id=str(account_id),
        user_id=str(user_id),
        context_data=context_data,
    )
