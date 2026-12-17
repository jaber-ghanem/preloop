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

from typing import Any, cast
from uuid import UUID

from sqlalchemy.orm import Session

from preloop.models.crud import (
    crud_ai_model,
    crud_api_usage,
    crud_audit_log,
    crud_budget_spend,
    crud_flow_execution,
    crud_gateway_subject,
    crud_managed_agent_ai_model_binding,
    crud_runtime_session,
    crud_secret_reference,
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
    """Return the account's runtime sessions, ordered by source id.

    Not by start time: a subagent's first turn creates its parent's row in
    the same request, and the two start within microseconds of each other in
    an order the contract does not promise. A parent's source id is a prefix
    of its child's, so it sorts first.
    """
    rows = crud_runtime_session.get_multi(
        db, account_id=str(account_id), limit=_ROW_LIMIT
    )
    return sorted(rows, key=lambda row: row.session_source_id)


#: ``ApiUsage.meta_data`` keys a fixture opts into with ``observe:
#: usage_details``. Every usage row carries ``usage_details`` (the merged
#: provider usage block), so making it contract for all fixtures would
#: rewrite every one of them; the provider-adapter fixtures that pin what
#: lands there (OpenRouter's reported cost, Model Studio's cache mode, the
#: serving provider) ask for it.
USAGE_DETAIL_META_KEYS = ("usage_details", "upstream_provider")

#: More ``ApiUsage.meta_data`` keys, for ``observe: governance_meta``: the
#: truncation evidence, the warnings a row carries, and the budget decision.
GOVERNANCE_META_KEYS = ("context_truncated_suspected", "usage_warnings", "budget")


#: More ``ApiUsage.meta_data`` keys, for ``observe: accounting_meta``: how the
#: row was priced, the retry fingerprint, and the token-consistency warnings.
ACCOUNTING_META_KEYS = (
    "purpose",
    "request_fingerprint",
    "retry_of_api_usage_id",
    "pricing_override_id",
    "pricing_snapshot",
    "billing_path",
    "subscription_use",
    "usage_warnings",
    "usage_details",
)


def project_budget_spend(row: Any) -> dict[str, Any]:
    """Project one spend bucket the usage write rolled the request into."""
    return {
        "subject_type": row.subject_type,
        "subject_id": str(row.subject_id) if row.subject_id else None,
        "model_alias": row.model_alias,
        "period": getattr(row.period, "value", row.period),
        "spend_usd": row.spend_usd,
    }


def project_api_usage(
    row: Any, extra_meta_keys: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Project one ``ApiUsage`` row onto the accounting contract fields."""
    projected: dict[str, Any] = {
        name: getattr(row, name, None) for name in API_USAGE_FIELDS
    }
    meta = getattr(row, "meta_data", None) or {}
    projected["meta_data"] = {
        key: meta[key]
        for key in (*API_USAGE_META_KEYS, *extra_meta_keys)
        if key in meta
    }
    return projected


def project_runtime_session(row: Any) -> dict[str, Any]:
    """Project one ``RuntimeSession`` row onto the session-identity contract."""
    return {name: getattr(row, name, None) for name in RUNTIME_SESSION_FIELDS}


def project_flow_execution(db: Session, execution_id: str) -> dict[str, Any]:
    """Project a flow execution onto the governance contract.

    The ceilings, the failure breaker and the context checks all end an
    execution; the status, the category and the milestone log are how the
    operator finds out why.
    """
    from preloop.models.models import FlowExecutionLog

    execution = crud_flow_execution.get(db, id=execution_id)
    assert execution is not None
    receipt = getattr(execution, "startup_receipt", None) or {}
    milestones = (
        db.query(FlowExecutionLog)
        .filter(
            FlowExecutionLog.execution_id == execution.id,
            FlowExecutionLog.log_type == "milestone",
        )
        .all()
    )
    return {
        "status": execution.status,
        "failure_category": getattr(execution, "failure_category", None),
        "error_message": getattr(execution, "error_message", None),
        "context_truncated_suspected": receipt.get("context_truncated_suspected"),
        "milestones": sorted(
            (cast(dict[str, Any], m.metadata_) or {}).get("milestone") or m.message
            for m in milestones
        ),
    }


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


def project_gateway_subject(row: Any) -> dict[str, Any]:
    """Project one ``GatewaySubject`` onto the identity contract (matrix A3-A5).

    Trusted upstreams, Claude seats and IdP tokens all resolve a subject
    instead of a Preloop user; which key it hangs off and whether it linked
    to an existing member is the whole of what the gateway decided.
    """
    return {
        "external_subject": row.external_subject,
        "email": row.email,
        "api_key_id": str(row.api_key_id),
        "linked_user": row.linked_user_id is not None,
    }


def project_audit_entry(row: Any) -> dict[str, Any]:
    """Project one audit row onto what an auth refusal must leave behind."""
    details = getattr(row, "details", None) or {}
    return {
        "action": row.action,
        "status": row.status,
        "error_type": details.get("error_type"),
    }


def project_model_secret(row: Any) -> dict[str, Any]:
    """Project a model's ``SecretReference`` without its material.

    A credential refresh is invisible on the wire except for the new bearer;
    the version bump and rotation stamp are the durable proof.
    """
    meta = getattr(row, "meta_data", None) or {}
    return {
        "secret_kind": row.secret_kind,
        "status": row.status,
        "version": row.version,
        "rotated": row.rotated_at is not None,
        "credential_type": meta.get("credential_type"),
    }


def project_credential_verdict(row: Any) -> dict[str, Any]:
    """Project a model secret's standing provider verdict, without its text.

    A rejection is set by a 401 (or 402) and cleared by the next success;
    its timestamps and the provider's wording are not contract.
    """
    rejection = row.upstream_credential_rejection
    return {
        "rejected": rejection is not None,
        "status_code": (rejection or {}).get("status_code"),
    }


def collect(
    db: Session, account_id: UUID, *, observe: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return every recorded side effect for ``account_id``.

    Args:
        db: The session owning the test transaction.
        account_id: Account whose rows to project.
        observe: Opt-in extra projections. ``ai_model: True`` adds the
            account's model rows; ``agent_ids`` adds those agents' bindings;
            ``gateway_subject``, ``audit_log`` and ``model_secret`` add those
            projections; ``usage_details`` adds ``USAGE_DETAIL_META_KEYS`` to
            each usage row's ``meta_data``; ``accounting_meta`` adds
            ``ACCOUNTING_META_KEYS``; ``budget_spend`` adds the spend
            buckets; ``quota_readings``, ``credential_effects``,
            ``unpriced_alert``, ``session_events`` and ``gateway_alerts``
            (lists the seeding
            fills) add what the background writers were handed;
            ``recorded_payload`` (a list the seeding fills) adds the
            payloads usage recording was handed. Each
            is keyed separately so fixtures that do not ask for it are
            unchanged.

    Returns:
        A mapping with ``api_usage`` and ``runtime_session`` lists, each
        projected onto its allowlisted fields and ordered deterministically,
        plus any requested extra projection.
    """
    db.flush()
    observe = observe or {}
    extra_meta_keys = USAGE_DETAIL_META_KEYS if observe.get("usage_details") else ()
    if observe.get("governance_meta"):
        extra_meta_keys = (*extra_meta_keys, *GOVERNANCE_META_KEYS)
    if observe.get("accounting_meta"):
        extra_meta_keys = (*extra_meta_keys, *ACCOUNTING_META_KEYS)
    seeded = set(observe.get("skip_usage_ids") or [])
    effects: dict[str, Any] = {
        "api_usage": [
            project_api_usage(r, extra_meta_keys)
            for r in api_usage_rows(db, account_id)
            if str(r.id) not in seeded
        ],
        "runtime_session": [
            project_runtime_session(r) for r in runtime_session_rows(db, account_id)
        ],
    }
    if observe.get("flow_execution"):
        effects["flow_execution"] = project_flow_execution(db, observe["execution_id"])
    if "policy_effects" in observe:
        effects["policy_effects"] = list(observe["policy_effects"])
    for captured in (
        "quota_readings",
        "credential_effects",
        "unpriced_alert",
        "session_events",
        "gateway_alerts",
    ):
        if captured in observe:
            effects[captured] = list(observe[captured])
    if observe.get("budget_spend"):
        spend = crud_budget_spend.get_multi(
            db, account_id=str(account_id), limit=_ROW_LIMIT
        )
        effects["budget_spend"] = sorted(
            (project_budget_spend(r) for r in spend),
            key=lambda b: (b["subject_type"], b["model_alias"] or "", b["period"]),
        )
    if "recorded_payload" in observe:
        effects["recorded_payload"] = list(observe["recorded_payload"])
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
    if observe.get("gateway_subject"):
        subjects = crud_gateway_subject.list_for_account(db, account_id=account_id)
        effects["gateway_subject"] = sorted(
            (project_gateway_subject(r) for r in subjects),
            key=lambda s: s["external_subject"],
        )
    if observe.get("audit_log"):
        entries = crud_audit_log.get_by_account(
            db, account_id=account_id, limit=_ROW_LIMIT
        )
        effects["audit_log"] = [
            project_audit_entry(r)
            for r in sorted(entries, key=lambda r: (r.timestamp, r.action))
        ]
    if "credential_effects" in observe:
        verdicts = []
        for model in crud_ai_model.get_by_account(db, account_id=account_id):
            if model.credentials_secret_id is None:
                continue
            secret = crud_secret_reference.get_for_account(
                db,
                secret_id=str(model.credentials_secret_id),
                account_id=str(account_id),
            )
            if secret is not None:
                verdicts.append(project_credential_verdict(secret))
        effects["credential_verdict"] = verdicts
    if observe.get("model_secret"):
        secrets = []
        for model in crud_ai_model.get_by_account(db, account_id=account_id):
            if model.credentials_secret_id is None:
                continue
            secret = crud_secret_reference.get_for_account(
                db,
                secret_id=str(model.credentials_secret_id),
                account_id=str(account_id),
            )
            if secret is not None:
                secrets.append(project_model_secret(secret))
        effects["model_secret"] = secrets
    return effects
