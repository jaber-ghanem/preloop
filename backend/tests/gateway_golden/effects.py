"""Read back the rows a gateway request wrote, projected to contract fields.

Matrix section 7 is the half of the drop-in contract that is invisible on the
wire: a Rust gateway can return byte-identical SSE and still bill the wrong
account, lose the cache-token split, or forget to reopen a runtime session.
G4 is the gate for that, so every fixture carries a projection of the rows its
request produced.

Projection is allowlist-driven (see ``corpus.API_USAGE_FIELDS``). Reads go
through ``preloop.models.crud`` per ``AGENTS.md`` rather than through ad-hoc
``db.query(ApiUsage)`` calls, which is also what lets one definition replace
the ~35 private ``_latest_usage``/``_usage_rows`` helpers in the suite.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from preloop.models.crud import (
    crud_ai_model,
    crud_api_usage,
    crud_managed_agent_ai_model_binding,
    crud_runtime_session,
)

from .corpus import API_USAGE_FIELDS, API_USAGE_META_KEYS, RUNTIME_SESSION_FIELDS

#: Upper bound on rows read back per table. A single recorded request writes
#: a handful; anything beyond this means the fixture is not isolated.
_ROW_LIMIT = 50


def api_usage_rows(
    db: Session,
    account_id: UUID | None = None,
    *,
    endpoint: str | None = None,
) -> list[Any]:
    """Return gateway usage rows, oldest first.

    Args:
        db: The session owning the test transaction.
        account_id: Restrict to one account. Omit inside a rolled-back test
            transaction that only ever holds one account's rows.
        endpoint: Restrict to one gateway route.

    Returns:
        The matching rows, oldest first.
    """
    rows = crud_api_usage.get_multi(
        db,
        account_id=str(account_id) if account_id else None,
        limit=_ROW_LIMIT,
    )
    if endpoint is not None:
        rows = [row for row in rows if row.endpoint == endpoint]
    return sorted(rows, key=lambda row: row.timestamp)


def latest_api_usage(db: Session, account_id: UUID) -> Any | None:
    """Return the account's most recent gateway usage row, if any."""
    rows = api_usage_rows(db, account_id)
    return rows[-1] if rows else None


def runtime_session_rows(db: Session, account_id: UUID) -> list[Any]:
    """Return the account's runtime sessions, oldest first."""
    rows = crud_runtime_session.get_multi(
        db, account_id=str(account_id), limit=_ROW_LIMIT
    )
    return sorted(rows, key=lambda row: row.started_at)


def project_api_usage(row: Any) -> dict[str, Any]:
    """Project one ``ApiUsage`` row onto the accounting contract fields."""
    projected: dict[str, Any] = {
        name: getattr(row, name, None) for name in API_USAGE_FIELDS
    }
    meta = getattr(row, "meta_data", None) or {}
    projected["meta_data"] = {
        key: meta[key] for key in API_USAGE_META_KEYS if key in meta
    }
    return projected


def project_runtime_session(row: Any) -> dict[str, Any]:
    """Project one ``RuntimeSession`` row onto the session-identity contract."""
    return {name: getattr(row, name, None) for name in RUNTIME_SESSION_FIELDS}


def project_ai_model(row: Any) -> dict[str, Any]:
    """Project one ``AIModel`` row onto the model-inventory contract.

    Autoregistration (matrix M7) is a write the client never sees: the proof
    that it happened is the sibling row, its alias, the secret it shares with
    the template, and the markers it carries.
    """
    meta = getattr(row, "meta_data", None) or {}
    gateway = meta.get("gateway") or {}
    return {
        "model_alias": gateway.get("model_alias"),
        "provider_name": row.provider_name,
        "model_identifier": row.model_identifier,
        "gateway_enabled": gateway.get("enabled"),
        "credentials_secret_id": (
            str(row.credentials_secret_id) if row.credentials_secret_id else None
        ),
        "managed_by": meta.get("managed_by"),
        "upstream_verification": meta.get("upstream_verification"),
    }


def project_model_binding(row: Any) -> dict[str, Any]:
    """Project one managed-agent model binding onto the authorization contract."""
    return {
        "managed_agent_id": str(row.managed_agent_id),
        "ai_model_id": str(row.ai_model_id),
        "config_key": row.config_key,
        "gateway_alias": row.gateway_alias,
        "binding_type": row.binding_type,
        "is_primary": row.is_primary,
        "status": row.status,
    }


def collect(
    db: Session, account_id: UUID, *, observe: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return every recorded side effect for ``account_id``.

    Args:
        db: The session owning the test transaction.
        account_id: Account whose rows to project.
        observe: Opt-in extra projections. ``ai_model: True`` adds the
            account's model rows; ``agent_ids`` adds those agents' bindings.
            Both are keyed separately so fixtures that do not ask for them
            are unchanged.

    Returns:
        A mapping with ``api_usage`` and ``runtime_session`` lists, each
        projected onto its allowlisted fields and ordered deterministically,
        plus any requested extra projection.
    """
    db.flush()
    effects: dict[str, Any] = {
        "api_usage": [project_api_usage(r) for r in api_usage_rows(db, account_id)],
        "runtime_session": [
            project_runtime_session(r) for r in runtime_session_rows(db, account_id)
        ],
    }
    observe = observe or {}
    if observe.get("ai_model"):
        rows = crud_ai_model.get_by_account(db, account_id=account_id)
        effects["ai_model"] = sorted(
            (project_ai_model(r) for r in rows),
            key=lambda m: (m["model_alias"] or "", m["model_identifier"]),
        )
    agent_ids = [str(a) for a in observe.get("agent_ids") or []]
    if agent_ids:
        by_agent = crud_managed_agent_ai_model_binding.list_for_agents(
            db,
            account_id=str(account_id),
            agent_ids=agent_ids,
            include_inactive=True,
        )
        effects["model_binding"] = [
            project_model_binding(row)
            for agent_id in agent_ids
            for row in sorted(
                by_agent.get(agent_id, []),
                key=lambda b: (b.config_key or "", b.gateway_alias or ""),
            )
        ]
    return effects
